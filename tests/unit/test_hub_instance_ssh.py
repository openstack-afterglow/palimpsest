"""The oci-root carrier's SSH plan: which server arguments, keys and shell, or why none.

No SSH server runs here. The argument vector is unverified against a real binary.
"""

import base64
import stat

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


def test_image_shell_is_used_when_it_exists_and_logins_are_key_only():
    chosen = ssh.plan([KEY], ROOT + "/bin/bash\n", executable=lambda path: path == "/bin/bash")
    assert chosen["shell"] == "image" and chosen["path"] == "/bin/bash"
    argv = chosen["argv"]
    assert argv[0] == "/.palimpsest/carrier/pal/bin/dropbear"
    assert "-s" in argv and "-c" not in argv  # No password logins; no forced command.
    assert argv[argv.index("-r") + 1] == "/.palimpsest/state/ssh/host_ed25519"
    assert argv[argv.index("-D") + 1] == "/.palimpsest/state/ssh"
    assert argv[argv.index("-p") + 1] == "22"
    default = ssh.plan([KEY], ROOT + "\n", executable=lambda path: path == "/bin/sh")
    assert (default["shell"], default["path"]) == ("image", "/bin/sh")


@pytest.mark.parametrize("shell", ["/bin/bash", "/usr/sbin/nologin-missing", "relative/sh", ""])
def test_an_image_without_a_usable_shell_gets_the_labelled_carrier_busybox(shell):
    chosen = ssh.plan([KEY], ROOT + shell + "\n", executable=lambda path: False)
    assert chosen["shell"] == "carrier-busybox" and "-s" in chosen["argv"]
    forced = chosen["argv"][chosen["argv"].index("-c") + 1]
    assert forced.startswith("/.palimpsest/carrier/pal/bin/busybox sh -c ")
    assert "$SSH_ORIGINAL_COMMAND" in forced and "/.palimpsest/state/ssh/banner" in forced
    assert "not part of the image" in ssh.BANNER


def test_host_key_line_is_taken_from_the_key_tool_output_and_validated():
    output = "Public key portion is:\n" + KEY + " root@host\nFingerprint: sha1!! aa:bb\n"
    assert ssh.public_host_key(output) == KEY
    assert ssh.public_host_key("Public key portion is:\nssh-ed25519 !!!\n") is None
    assert ssh.public_host_key("") is None


@pytest.fixture
def carrier(tmp_path, monkeypatch):
    directory = tmp_path / "state/ssh"
    monkeypatch.setattr(ssh, "DIRECTORY", str(directory))
    monkeypatch.setattr(ssh, "HOST_KEY", str(directory / "host_ed25519"))
    calls, lines, spawned = [], [], []

    def run(argv, timeout=30, data=None):
        calls.append(list(argv))
        if "-y" in argv:
            return "Public key portion is:\n" + public_key(b"h" * 32) + " root@host\n"
        (directory / "host_ed25519").write_bytes(b"private")
        return ""

    def spawn(argv):
        spawned.append(argv)
        return 4321

    def console(event, **fields):
        lines.append((event, fields))

    return directory, calls, lines, spawned, run, spawn, console


def test_start_writes_only_nova_keys_generates_the_host_key_once_and_prints_it(carrier):
    directory, calls, lines, spawned, run, spawn, console = carrier
    passwd = {"/etc/passwd": ROOT + "/bin/sh\n"}
    assert ssh.start([KEY], console=console, run=run, spawn=spawn, read=passwd.get) == 4321
    assert (directory / "authorized_keys").read_text() == KEY + "\n"
    assert stat.S_IMODE((directory / "authorized_keys").stat().st_mode) == 0o600
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert [call[1:3] for call in calls] == [["-t", "ed25519"], ["-y", "-f"]]
    host = public_key(b"h" * 32)
    assert lines[-1] == ("ssh-host-key", {"fingerprint": init.key_fingerprint(host), "key": host})
    assert lines[-2][0] == "ssh" and lines[-2][1]["available"] == 1 and lines[-2][1]["user"] == "root"
    assert len(spawned) == 1 and "-s" in spawned[0]
    # A reboot keeps the host key that clients pinned.
    calls.clear()
    assert ssh.start([KEY], console=console, run=run, spawn=spawn, read=passwd.get) == 4321
    assert [call[1:3] for call in calls] == [["-y", "-f"]]


def test_start_failure_is_a_console_line_and_never_an_exception(carrier):
    directory, calls, lines, spawned, run, spawn, console = carrier
    passwd = {"/etc/passwd": ROOT + "/bin/sh\n"}
    assert ssh.start([], console=console, run=run, spawn=spawn, read=passwd.get) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "no_key_pair"}) and not directory.exists()

    def broken(argv, timeout=30, data=None):
        init.fail("command_failed")

    assert ssh.start([KEY], console=console, run=broken, spawn=spawn, read=passwd.get) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "server_start_failed"}) and spawned == []

    def unreadable(argv, timeout=30, data=None):
        (directory / "host_ed25519").write_bytes(b"private")
        return "garbage"

    assert ssh.start([KEY], console=console, run=unreadable, spawn=spawn, read=passwd.get) is None
    assert lines[-1] == ("ssh", {"available": 0, "reason": "host_key_unreadable"}) and spawned == []
