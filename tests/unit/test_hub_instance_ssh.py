"""The oci-root carrier's SSH plan: which server arguments, keys and shell, or why none.

No SSH server runs here. The argument vector was chosen from the pinned Dropbear 2022.83's own
option list; that it works is shown only by a carrier boot.
"""

import base64
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading

import pytest

from palimpsest_local import hub_instance_root as init
from palimpsest_local import hub_instance_ssh as ssh


def public_key(payload=b"k" * 32):
    kind = "ssh-ed25519"
    blob = len(kind).to_bytes(4, "big") + kind.encode() + len(payload).to_bytes(4, "big") + payload
    return kind + " " + base64.b64encode(blob).decode()


ROOT = "root:x:0:0:root:/root:"
KEY = public_key()


def test_no_key_pair_or_no_root_account_means_no_server_and_says_why():
    assert ssh.plan([], ROOT + "/bin/sh\n") == {"available": False, "reason": "no_key_pair"}
    for passwd in (None, "", "app:x:1000:1000::/home/app:/bin/sh\n", "root:x:1:1:root:/root:/bin/sh\n"):
        assert ssh.plan([KEY], passwd) == {"available": False, "reason": "image_has_no_root_account"}


def test_image_shell_is_used_when_it_is_executable_and_listed_and_logins_are_key_only():
    chosen = ssh.plan([KEY], ROOT + "/bin/bash\n", "# shells\n/bin/sh\n/bin/bash\n", lambda path: path == "/bin/bash")
    assert chosen["shell"] == "image" and chosen["path"] == "/bin/bash" and chosen["home"] == "/root"
    argv = chosen["argv"]
    # The dynamically linked server runs through the carrier's own loader and libraries.
    assert argv[:4] == [
        "/.palimpsest/carrier/lib64/ld-linux-x86-64.so.2",
        "--library-path",
        "/.palimpsest/carrier/usr/lib/x86_64-linux-gnu",
        "/.palimpsest/carrier/pal/bin/dropbear",
    ]
    options = argv[4:]
    # Only options the pinned Dropbear 2022.83 has: -s (key-only logins), no -D (key directory),
    # no forced command, no -B.
    assert [item for item in options if item.startswith("-")] == ["-F", "-E", "-s", "-m", "-p", "-r"]
    assert options[options.index("-r") + 1] == "/.palimpsest/state/ssh/host_ed25519"
    assert options[options.index("-p") + 1] == "22"
    default = ssh.plan([KEY], ROOT + "\n", None, lambda path: path == "/bin/sh")
    assert (default["shell"], default["path"]) == ("image", "/bin/sh")


@pytest.mark.parametrize(
    ("shell", "shells", "executable", "reason"),
    [
        ("/bin/bash", None, False, "image_has_no_usable_shell"),
        ("relative/sh", None, True, "image_has_no_usable_shell"),
        ("", None, False, "image_has_no_usable_shell"),
        # Dropbear refuses a shell that getusershell(3) does not offer.
        ("/bin/bash", None, True, "image_shell_not_listed"),
        ("/usr/sbin/nologin", "/bin/sh\n/bin/bash\n", True, "image_shell_not_listed"),
        ("/bin/sh", "# only a comment\n", True, "image_shell_not_listed"),
    ],
)
def test_an_image_whose_root_has_no_usable_listed_shell_gets_no_ssh_and_a_reason(shell, shells, executable, reason):
    """Review P2-2: a forced command would still run through the missing shell, so no fallback is offered."""
    assert ssh.plan([KEY], ROOT + shell + "\n", shells, lambda path: executable) == {
        "available": False,
        "reason": reason,
    }
    assert not hasattr(ssh, "BANNER")


def test_an_unusable_home_of_root_is_refused():
    for home in ("relative", "/root/../etc", "/a/./b"):
        chosen = ssh.plan([KEY], f"root:x:0:0:root:{home}:/bin/sh\n", None, lambda path: True)
        assert chosen == {"available": False, "reason": "image_root_home_invalid"}


def test_host_key_line_is_taken_from_the_key_tool_output_and_validated():
    output = "Public key portion is:\n" + KEY + " root@host\nFingerprint: sha1!! aa:bb\n"
    assert ssh.public_host_key(output) == KEY
    assert ssh.public_host_key("Public key portion is:\nssh-ed25519 !!!\n") is None
    assert ssh.public_host_key("") is None


def test_keys_replace_what_the_image_ships_with_modes_the_server_accepts_and_never_follow_a_symlink(tmp_path):
    image = tmp_path / "image"
    (image / "root/.ssh").mkdir(parents=True)
    os.chmod(image / "root", 0o777)
    (image / "root/.ssh/authorized_keys").write_text("ssh-ed25519 AAAA image-key\n")
    target = ssh.install_keys("/root", [KEY], prefix=str(image))
    assert target == str(image / "root/.ssh/authorized_keys") and open(target).read() == KEY + "\n"
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert stat.S_IMODE((image / "root/.ssh").stat().st_mode) == 0o700
    assert stat.S_IMODE((image / "root").stat().st_mode) == 0o755  # No longer group- or world-writable.
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    ssh.install_keys("/home/admin", [KEY], prefix=str(fresh))
    assert stat.S_IMODE((fresh / "home/admin").stat().st_mode) == 0o700
    outside = tmp_path / "outside"
    outside.mkdir()
    for name, link in (("a", "root"), ("b", "root/.ssh"), ("c", "root/.ssh/authorized_keys")):
        image = tmp_path / name
        (image / "root/.ssh").mkdir(parents=True)
        path = image / link
        if path.is_dir():
            shutil.rmtree(path)
        path.symlink_to(outside)
        with pytest.raises(init.BootError) as error:
            ssh.install_keys("/root", [KEY], prefix=str(image))
        assert error.value.code == "ssh_home_unsafe" and list(outside.iterdir()) == []


def test_available_means_an_ssh_banner_was_read_from_the_port_not_that_a_process_started():
    """Review P2-2: a server that rejects its arguments or cannot bind must not be announced."""
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        listener = socket.create_server(("127.0.0.1", 0))
        port = listener.getsockname()[1]

        def serve(banner):
            connection, _ = listener.accept()
            connection.sendall(banner)
            connection.close()

        thread = threading.Thread(target=serve, args=(b"SSH-2.0-dropbear_2022.83\r\n",))
        thread.start()
        assert ssh.listening(sleeper.pid, port=port, seconds=3) is None
        thread.join()
        thread = threading.Thread(target=serve, args=(b"HTTP/1.1 400\r\n",))
        thread.start()
        assert ssh.listening(sleeper.pid, port=port, seconds=0.3) == "server_not_listening"
        thread.join()
        listener.close()
        assert ssh.listening(sleeper.pid, port=port, seconds=0.3) == "server_not_listening"
    finally:
        sleeper.kill()
    exited = subprocess.Popen([sys.executable, "-c", "raise SystemExit(1)"])
    assert ssh.listening(exited.pid, port=port, seconds=5) == "server_exited"


@pytest.fixture
def carrier(tmp_path, monkeypatch):
    directory = tmp_path / "state/ssh"
    monkeypatch.setattr(ssh, "DIRECTORY", str(directory))
    monkeypatch.setattr(ssh, "HOST_KEY", str(directory / "host_ed25519"))
    (tmp_path / "image").mkdir()
    calls, lines, spawned = [], [], []

    def run(argv, timeout=30, data=None):
        calls.append(list(argv))
        if "-y" in argv:
            return "Public key portion is:\n" + public_key(b"h" * 32) + " root@host\n"
        (directory / "host_ed25519").write_bytes(b"private")
        os.chmod(directory / "host_ed25519", 0o600)
        return ""

    def spawn(argv):
        spawned.append(argv)
        return 4321

    def console(event, **fields):
        lines.append((event, fields))

    files = {"/etc/passwd": ROOT + "/bin/sh\n"}
    common = {"console": console, "spawn": spawn, "read": files.get, "prefix": str(tmp_path / "image")}
    monkeypatch.setattr(ssh.os, "access", lambda path, mode: path == "/bin/sh")
    return directory, calls, lines, spawned, run, common


def test_start_writes_only_nova_keys_generates_the_host_key_once_and_prints_it(carrier, tmp_path):
    directory, calls, lines, spawned, run, common = carrier
    assert ssh.start([KEY], run=run, check=lambda pid: None, **common) == 4321
    assert (tmp_path / "image/root/.ssh/authorized_keys").read_text() == KEY + "\n"
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert [call[3].rsplit("/", 1)[1] for call in calls] == ["dropbearkey", "dropbearkey"]
    assert [call[4:6] for call in calls] == [["-t", "ed25519"], ["-y", "-f"]]
    host = public_key(b"h" * 32)
    assert lines[-1] == ("ssh-host-key", {"fingerprint": init.key_fingerprint(host), "key": host})
    assert lines[-2] == ("ssh", {"available": 1, "user": "root", "port": 22, "shell": "/bin/sh"})
    assert len(spawned) == 1 and "-s" in spawned[0]
    # A reboot keeps the host key that clients pinned.
    calls.clear()
    assert ssh.start([KEY], run=run, check=lambda pid: None, **common) == 4321
    assert [call[4:6] for call in calls] == [["-y", "-f"]]
    # A host key that others could read is not used.
    os.chmod(directory / "host_ed25519", 0o644)
    assert ssh.start([KEY], run=run, check=lambda pid: None, **common) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "host_key_unsafe"})


def test_a_server_that_does_not_answer_is_reported_unavailable(carrier):
    directory, calls, lines, spawned, run, common = carrier
    assert ssh.start([KEY], run=run, check=lambda pid: "server_exited", **common) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "server_exited"})
    assert not [line for line in lines if line[0] == "ssh-host-key"]


def test_start_failure_is_a_console_line_and_never_an_exception(carrier):
    directory, calls, lines, spawned, run, common = carrier
    assert ssh.start([], run=run, **common) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "no_key_pair"}) and not directory.exists()

    def broken(argv, timeout=30, data=None):
        init.fail("command_failed")

    assert ssh.start([KEY], run=broken, **common) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "server_start_failed"}) and spawned == []

    def unreadable(argv, timeout=30, data=None):
        (directory / "host_ed25519").write_bytes(b"private")
        os.chmod(directory / "host_ed25519", 0o600)
        return "garbage"

    assert ssh.start([KEY], run=unreadable, **common) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "host_key_unreadable"}) and spawned == []
