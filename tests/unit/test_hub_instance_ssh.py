"""The oci-root carrier's SSH plan: which server arguments, keys and shell, or why none.

No SSH server runs here. The argument vector was chosen from the pinned Dropbear 2022.83's own
option list; that it works is shown only by a carrier boot.
"""

import base64
import errno
import os
import re
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time

import pytest

from palimpsest_local import hub_instance_root as init
from palimpsest_local import hub_instance_ssh as ssh
from palimpsest_local import hub_instance_supervisor as supervision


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
    # Kernel ELF execution is the same at listener startup and during connection re-exec.
    assert argv[0] == "/.palimpsest/carrier/pal/bin/dropbear"
    options = argv[1:]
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


def test_a_reboot_keeps_the_keys_the_user_added_and_manages_only_the_nova_keys(tmp_path):
    """Review P3: authorized_keys was rewritten from the Nova keys on every boot."""
    image, record = tmp_path / "image", tmp_path / "state/nova_keys"
    record.parent.mkdir()
    (image / "root/.ssh").mkdir(parents=True)
    target = image / "root/.ssh/authorized_keys"
    target.write_text("ssh-ed25519 AAAA image-key\n")
    other = public_key(b"o" * 32)
    # First boot: exactly the Nova keys, and a record of what was written.
    ssh.install_keys("/root", [KEY], prefix=str(image), record=str(record))
    assert target.read_text() == KEY + "\n" and record.read_text() == "home=/root\n" + KEY + "\n"
    assert stat.S_IMODE(record.stat().st_mode) == 0o600
    # The user adds a key with options, a comment and a second plain key.
    added = f'command="/usr/bin/backup" {other} backup@host\n# my laptop\n{public_key(b"l" * 32)} me@laptop\n'
    target.write_text(KEY + "\n" + added)
    ssh.install_keys("/root", [KEY], prefix=str(image), record=str(record))
    assert target.read_text() == KEY + "\n" + added and stat.S_IMODE(target.stat().st_mode) == 0o600
    # The key pair's lines are managed: a removed Nova line comes back, a replaced one goes away.
    target.write_text(added)
    rotated = public_key(b"r" * 32)
    ssh.install_keys("/root", [rotated], prefix=str(image), record=str(record))
    assert target.read_text() == rotated + "\n" + added and record.read_text() == "home=/root\n" + rotated + "\n"
    target.write_text(KEY + "\n" + rotated + "\n" + added)  # KEY is no longer managed: it is the user's now.
    ssh.install_keys("/root", [rotated], prefix=str(image), record=str(record))
    assert target.read_text() == rotated + "\n" + KEY + "\n" + added
    # An unsafe record is not a first boot: refuse to touch either file.
    record.unlink()
    record.symlink_to(target)
    with pytest.raises(init.BootError) as error:
        ssh.install_keys("/root", [rotated], prefix=str(image), record=str(record))
    assert error.value.code == ssh.REVOKED_UNPROVEN
    assert record.is_symlink() and target.read_text() == rotated + "\n" + KEY + "\n" + added


def test_a_legacy_key_record_is_bound_to_the_current_home_before_rotation(tmp_path):
    image, record, target = booted(tmp_path)
    record.write_text(OLD + "\n")
    ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))
    assert entries(record) == ["home=/root", NEW] and entries(target) == [NEW, *ADDED]


def test_files_of_the_image_are_read_without_blocking_and_only_when_regular(tmp_path):
    """Review P3: a FIFO at /etc/passwd must not block PID 1; a device must not be read without end."""
    plain = tmp_path / "passwd"
    plain.write_text("root:x:0:0:root:/root:/bin/sh\n")
    assert supervision.read_text(str(plain)) == "root:x:0:0:root:/root:/bin/sh\n"
    assert supervision.read_text(str(plain), limit=4) == "root"
    (tmp_path / "link").symlink_to(plain)
    assert supervision.read_text(str(tmp_path / "link")) == "root:x:0:0:root:/root:/bin/sh\n"
    assert supervision.read_text(str(tmp_path / "link"), follow=False) is None
    os.mkfifo(tmp_path / "fifo")
    started = time.time()
    assert supervision.read_text(str(tmp_path / "fifo")) is None and time.time() - started < 2
    assert supervision.read_text("/dev/zero") is None and supervision.read_text(str(tmp_path)) is None
    assert supervision.read_text(str(tmp_path / "absent")) is None
    (tmp_path / "binary").write_bytes(b"\xff\xfeok\n")
    assert supervision.read_text(str(tmp_path / "binary")).endswith("ok\n")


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
    assert [call[0].rsplit("/", 1)[1] for call in calls] == ["dropbearkey", "dropbearkey"]
    assert [call[1:3] for call in calls] == [["-t", "ed25519"], ["-y", "-f"]]
    host = public_key(b"h" * 32)
    assert lines[-1] == ("ssh-host-key", {"fingerprint": init.key_fingerprint(host), "key": host})
    assert lines[-2] == ("ssh", {"available": 1, "user": "root", "port": 22, "shell": "/bin/sh"})
    assert len(spawned) == 1 and "-s" in spawned[0]
    assert (directory / "nova_keys").read_text() == "home=/root\n" + KEY + "\n"
    # A reboot keeps the host key that clients pinned, and the keys the user added meanwhile.
    calls.clear()
    with open(tmp_path / "image/root/.ssh/authorized_keys", "a") as stream:
        stream.write("ssh-ed25519 AAAAuser added@later\n")
    assert ssh.start([KEY], run=run, check=lambda pid: None, **common) == 4321
    assert [call[1:3] for call in calls] == [["-y", "-f"]]
    assert (tmp_path / "image/root/.ssh/authorized_keys").read_text() == KEY + "\nssh-ed25519 AAAAuser added@later\n"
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


def test_a_reboot_with_a_full_volume_keeps_the_keys_of_the_last_boot_instead_of_losing_ssh(tmp_path, monkeypatch):
    """Review R1: SSH is how the user frees space; a first boot still refuses what it cannot write."""
    image = tmp_path / "root"
    (image / "root").mkdir(parents=True)
    record = tmp_path / "nova-keys"
    target = ssh.install_keys("/root", [KEY], prefix=str(image), record=str(record))
    before = open(target).read()

    def full(path, data, mode=0o600):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(init, "write_private", full)
    warned = []
    again = ssh.install_keys(
        "/root",
        [KEY],
        prefix=str(image),
        record=str(record),
        warn=lambda event, **fields: warned.append((event, fields)),
    )
    assert again == target and open(target).read() == before and warned == [("ssh-keys", {"updated": 0})]
    fresh = tmp_path / "fresh"
    (fresh / "root").mkdir(parents=True)
    with pytest.raises(OSError):
        ssh.install_keys("/root", [KEY], prefix=str(fresh), record=str(tmp_path / "no-record"))


# --- a Nova key that was withdrawn (review S1) ----------------------------------------------------


class PowerLoss(BaseException):
    """The machine stopped here: nothing after this point ran."""


OLD, NEW, NEXT = public_key(b"a" * 32), public_key(b"b" * 32), public_key(b"c" * 32)
ADDED = [f'command="/usr/bin/backup" {public_key(b"o" * 32)} backup@host', "# my laptop", public_key(b"l" * 32) + " me"]


def booted(tmp_path):
    """An instance after its first boot with the Nova key OLD, and what the user added over SSH."""
    image, record = tmp_path / "image", tmp_path / "state/nova_keys"
    record.parent.mkdir()
    (image / "root").mkdir(parents=True)
    target = ssh.install_keys("/root", [OLD], prefix=str(image), record=str(record))
    with open(target, "a") as stream:
        stream.write("\n".join(ADDED) + "\n")
    return image, record, target


def faulty(monkeypatch, point, kind):
    """`write_private` whose write number `point` meets a full volume, or a power loss before or
    after it reached the disk. A full volume stays full for the rest of the boot."""
    real, count = init.write_private, [0]

    def write(path, data, mode=0o600):
        count[0] += 1
        if kind == "full" and count[0] >= point:
            raise OSError(28, "No space left on device")
        if kind == "cut-before" and count[0] == point:
            # What a cut between write and rename leaves: half of the new file, under its own name.
            fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
            os.write(fd, data[: len(data) // 2])
            os.close(fd)
            raise PowerLoss
        real(path, data, mode)
        if kind == "cut-after" and count[0] == point:
            raise PowerLoss

    monkeypatch.setattr(init, "write_private", write)
    return lambda: monkeypatch.setattr(init, "write_private", real)


def entries(path):
    return [line.strip() for line in open(path).read().splitlines() if line.strip()]


@pytest.mark.parametrize("later", [NEW, NEXT], ids=["same-keys-next-boot", "rotated-again-next-boot"])
@pytest.mark.parametrize("kind", ["full", "cut-before", "cut-after"])
@pytest.mark.parametrize("point", [1, 2, 3])
def test_a_key_rotation_stopped_at_any_write_never_leaves_a_withdrawn_key_usable(
    tmp_path, monkeypatch, point, kind, later
):
    """Review S1. The rotation OLD -> NEW writes the record, authorized_keys and the record again.

    The old source wrote authorized_keys first and the record once. A full volume at the first
    write left OLD in the file and SSH was started; a failure of the record after the file was
    written made the next boot take NEW for a key of the user's and keep it for ever.
    """
    image, record, target = booted(tmp_path)
    heal = faulty(monkeypatch, point, kind)
    warned = []
    try:
        ssh.install_keys(
            "/root", [NEW], prefix=str(image), record=str(record), warn=lambda event, **f: warned.append((event, f))
        )
        returned = True  # The caller starts the SSH server now.
    except PowerLoss:
        returned = False
    if returned:
        assert OLD not in entries(target)
        if kind == "full":
            expected = {1: {"updated": 0, "revoked": "removed"}, 2: {"updated": 0, "revoked": "removed"}}
            assert warned == [("ssh-keys", expected.get(point, {"updated": 1, "record": 0}))]
            # A new key is in the file only when the record names it.
            assert (NEW in entries(target)) == (point == 3)
    else:
        assert kind != "full"
    # At every point: what the user added is there, and the record names every managed line.
    assert [line for line in entries(target) if line in ADDED] == ADDED
    assert {line for line in entries(target) if line in (OLD, NEW)} <= set(entries(record))
    # The next boot, on a volume that can be written again.
    heal()
    warned.clear()
    ssh.install_keys(
        "/root", [later], prefix=str(image), record=str(record), warn=lambda event, **f: warned.append((event, f))
    )
    assert entries(target) == [later, *ADDED] and entries(record) == ["home=/root", later] and warned == []
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    # And a later rotation takes out exactly the key of that boot.
    ssh.install_keys("/root", [NEXT, OLD], prefix=str(image), record=str(record))
    assert entries(target) == [NEXT, OLD, *ADDED] and entries(record) == ["home=/root", NEXT, OLD]


def test_a_withdrawn_key_is_overwritten_in_place_when_no_new_file_can_be_written(tmp_path, monkeypatch):
    """A full volume: no rename, but the bytes of the withdrawn line can be replaced where they are."""
    image, record, target = booted(tmp_path)
    before = open(target, "rb").read()
    faulty(monkeypatch, 1, "full")
    warned = []
    ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record), warn=lambda e, **f: warned.append((e, f)))
    after = open(target, "rb").read()
    assert after == b"#" * len(OLD) + before[len(OLD) :] and len(after) == len(before)
    assert warned == [("ssh-keys", {"updated": 0, "revoked": "removed"})] and entries(record) == ["home=/root", OLD]
    # The same full volume boots again: nothing left to remove, the keys of the last boot stay.
    warned.clear()
    ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record), warn=lambda e, **f: warned.append((e, f)))
    assert open(target, "rb").read() == after and warned == [("ssh-keys", {"updated": 0, "revoked": "removed"})]
    # A withdrawn line with a carriage return, and one the user copied to the end, go as well.
    with open(target, "wb") as stream:
        stream.write((OLD + "\r\n" + ADDED[2] + "\n  " + OLD).encode())
    ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))
    assert entries(target) == ["#" * len(OLD), ADDED[2], "#" * (len(OLD) + 2)]


def test_ssh_is_not_started_when_a_withdrawn_key_cannot_be_proven_removed(carrier, tmp_path, monkeypatch):
    """Review S1: the old source printed `ssh-keys updated=0` and started the server with the old key."""
    directory, calls, lines, spawned, run, common = carrier
    target = tmp_path / "image/root/.ssh/authorized_keys"
    assert ssh.start([OLD], run=run, check=lambda pid: None, **common) == 4321
    with open(target, "a") as stream:
        stream.write(ADDED[2] + "\n")
    spawned.clear()
    faulty(monkeypatch, 1, "full")

    def read_only(path, lines):
        raise OSError(30, "Read-only file system")

    blank = ssh._blank
    monkeypatch.setattr(ssh, "_blank", read_only)
    # Unchanged Nova keys: the keys of the last boot serve, as before (review R1).
    assert ssh.start([OLD], run=run, check=lambda pid: None, **common) == 4321
    assert ("ssh-keys", {"updated": 0}) in lines and len(spawned) == 1
    # Nova lists another key and the file cannot be changed at all: no server.
    lines.clear()
    assert ssh.start([NEW], run=run, check=lambda pid: None, **common) is None
    assert lines == [("ssh", {"available": 0, "reason": "revoked_key_not_removed"})] and len(spawned) == 1
    assert OLD in entries(target)
    # Nor when the file is longer than what PID 1 reads of it, or is no longer readable.
    monkeypatch.setattr(ssh, "_blank", blank)
    monkeypatch.setattr(ssh, "KEYS_LIMIT", len(target.read_bytes()) - 1)
    with pytest.raises(init.BootError) as error:
        ssh.install_keys("/root", [NEW], prefix=str(tmp_path / "image"), record=str(directory / "nova_keys"))
    assert error.value.code == "revoked_key_not_removed" and OLD in entries(target)
    # A key the user took out of the file themselves needs no proof.
    monkeypatch.setattr(ssh, "KEYS_LIMIT", 1024 * 1024)
    monkeypatch.setattr(ssh, "_blank", read_only)
    target.write_text(ADDED[2] + "\n")
    assert ssh.start([NEW], run=run, check=lambda pid: None, **common) == 4321 and len(spawned) == 2


def test_oversized_authorized_keys_is_preserved_if_nova_did_not_revoke_a_key(tmp_path, monkeypatch):
    image, record, target = booted(tmp_path)
    before = ("# padding\n" * 110_000 + ADDED[-1] + "\n").encode()
    before = open(target, "rb").read() + before
    assert len(before) > ssh.KEYS_LIMIT
    with open(target, "wb") as stream:
        stream.write(before)
    with monkeypatch.context() as patch:
        faulty(patch, 1, "full")
        assert ssh.install_keys("/root", [OLD], prefix=str(image), record=str(record)) == target
        with pytest.raises(init.BootError) as error:
            ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))
        assert error.value.code == ssh.REVOKED_UNPROVEN
    ssh.install_keys("/root", [OLD], prefix=str(image), record=str(record))
    assert open(target, "rb").read() == before  # A writable volume must not truncate it either.


@pytest.mark.parametrize("kind", ["replace", "full"])
def test_revoking_nova_key_also_removes_edited_lines(tmp_path, monkeypatch, kind):
    image, record, target = booted(tmp_path)
    with open(target, "a") as stream:
        stream.write(
            f'\t{OLD.replace(" ", "  ")} workstation\ncommand="echo \\"hi\\" there",no-pty\t{OLD} other comment\n'
        )
    if kind == "full":
        faulty(monkeypatch, 1, "full")
    ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))
    remaining = [line for line in entries(target) if not line.startswith("#")]
    assert remaining == ([NEW] if kind == "replace" else []) + [ADDED[0], ADDED[2]]


def test_record_pins_root_home_across_reboots(tmp_path):
    image, record, target = booted(tmp_path)
    before = record.read_bytes()
    other = image / "home/admin/.ssh"
    other.mkdir(parents=True)
    other_keys = other / "authorized_keys"
    other_keys.write_text(ADDED[2] + "\n")
    with pytest.raises(init.BootError) as error:
        ssh.install_keys("/home/admin", [NEW], prefix=str(image), record=str(record))
    assert error.value.code == ssh.REVOKED_UNPROVEN
    assert record.read_bytes() == before and entries(target) == [OLD, *ADDED]
    assert entries(other_keys) == [ADDED[2]]
    ssh.install_keys("//root/", [NEW], prefix=str(image), record=str(record))
    assert entries(target) == [NEW, *ADDED]


def test_authorized_keys_tmp_fifo_is_unlinked_before_exclusive_open(tmp_path, monkeypatch):
    image = tmp_path / "image"
    (image / "root/.ssh").mkdir(parents=True)
    temporary = image / "root/.ssh/authorized_keys.tmp"
    os.mkfifo(temporary)
    real_open = os.open

    def open_exclusive(path, flags, *args, **kwargs):
        if path == str(temporary):
            assert not temporary.exists() and flags & os.O_EXCL  # Fail without blocking on the FIFO.
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_exclusive)
    assert entries(ssh.install_keys("/root", [KEY], prefix=str(image))) == [KEY]
    assert not temporary.exists()


@pytest.mark.parametrize("unreadable", ["keys", "record"])
def test_eio_reading_ssh_state_does_not_discard_user_keys(tmp_path, monkeypatch, unreadable):
    image, record, target = booted(tmp_path)
    before = record.read_bytes()
    real_open = os.open
    failed = []

    def fail_once(path, flags, *args, **kwargs):
        if path == (target if unreadable == "keys" else str(record)) and not failed:
            failed.append(path)
            raise OSError(5, "Input/output error")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", fail_once)
    with pytest.raises(init.BootError) as error:
        ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))
    assert error.value.code == ssh.REVOKED_UNPROVEN and record.read_bytes() == before
    assert failed and entries(target) == [OLD, *ADDED]


@pytest.mark.parametrize(
    ("short_file", "revoke"),
    [("record", True), ("keys", True), ("keys", False)],
    ids=["record-hides-revocation", "keys-with-revocation", "keys-without-revocation"],
)
def test_early_eof_is_not_a_complete_ssh_file(carrier, tmp_path, monkeypatch, short_file, revoke):
    directory, _, lines, spawned, run, common = carrier
    assert ssh.start([KEY, OLD], run=run, check=lambda pid: None, **common) == 4321
    target, record = tmp_path / "image/root/.ssh/authorized_keys", directory / ssh.NOVA_KEYS
    before_keys = (KEY + "\n" + OLD + "\n" + ADDED[-1] + "\n").encode()
    target.write_bytes(before_keys)
    before_record = record.read_bytes()
    watched = (record if short_file == "record" else target).stat()
    # A complete-looking prefix ending in a newline, but EOF before the reported size.
    cutoff = len(("home=/root\n" if short_file == "record" else "") + KEY + "\n")
    read = os.read

    def short_read(fd, count):
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == (watched.st_dev, watched.st_ino):
            count = min(count, max(0, cutoff - os.lseek(fd, 0, os.SEEK_CUR)))
        return read(fd, count)

    monkeypatch.setattr(os, "read", short_read)
    result = ssh.start([KEY] if revoke else [KEY, OLD], run=run, check=lambda pid: None, **common)
    if revoke:
        assert result is None and len(spawned) == 1
        assert lines[-1] == ("ssh", {"available": 0, "reason": ssh.REVOKED_UNPROVEN})
    else:
        assert result == 4321 and len(spawned) == 2
    assert target.read_bytes() == before_keys and record.read_bytes() == before_record


KIND, TOKEN = OLD.split()[:2]


@pytest.mark.parametrize("full", [False, True], ids=["writable", "full-disk"])
@pytest.mark.parametrize(
    "hidden",
    [
        f"# a note\r{OLD}",
        f"{ADDED[2]}\r{OLD}\r",
        "#" * 4200 + OLD,
        "x" * 4199 + " " + OLD,
        f"{KIND} {TOKEN[:20]}\t{TOKEN[20:]}",
        f"{KIND} {TOKEN[:20]}={TOKEN[20:]}",
        f"{KIND} {TOKEN[:20]}\x0b\x0c\xff{TOKEN[20:]} me",
        f'command="a\\"b c",no-pty {KIND}   {TOKEN}',
    ],
    ids=["cr-after-comment", "cr-only", "past-the-buffer", "past-the-buffer-2", "tab", "equals", "controls", "options"],
)
def test_a_withdrawn_key_is_removed_however_dropbear_can_still_read_it(tmp_path, monkeypatch, hidden, full):
    """The parser of the pinned Dropbear accepted the withdrawn key from each of these lines."""
    image, record, target = booted(tmp_path)
    with open(target, "wb") as stream:
        stream.write((ADDED[0] + "\n").encode() + hidden.encode("latin-1") + ("\n" + ADDED[2] + "\n").encode())
    if full:

        def refuse(*args, **kwargs):
            raise OSError(errno.ENOSPC, "full")

        monkeypatch.setattr(init, "write_private", refuse)
    ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))
    left = open(target, "rb").read()
    assert TOKEN.encode() not in re.sub(rb"[^A-Za-z0-9+/]", b"", left)
    assert ADDED[0].encode() in left and ADDED[2].encode() in left


def test_ssh_stays_off_when_the_overwrite_of_a_withdrawn_key_may_not_be_on_the_disk(tmp_path, monkeypatch):
    image, record, target = booted(tmp_path)

    def refuse(*args, **kwargs):
        raise OSError(errno.ENOSPC, "full")

    def lost(fd):
        raise OSError(errno.EIO, "fsync")

    monkeypatch.setattr(init, "write_private", refuse)
    monkeypatch.setattr(ssh.os, "fsync", lost)
    with pytest.raises(init.BootError, match="revoked_key_not_removed"):
        ssh.install_keys("/root", [NEW], prefix=str(image), record=str(record))


def test_a_directory_with_the_right_mode_is_not_changed_again(tmp_path, monkeypatch):
    image, record, target = booted(tmp_path)

    def refuse(*args, **kwargs):
        raise OSError(errno.EROFS, "read-only")

    monkeypatch.setattr(ssh.os, "chmod", refuse)
    monkeypatch.setattr(init, "write_private", refuse)
    ssh.install_keys("/root", [OLD], prefix=str(image), record=str(record))
    assert entries(target)[0] == OLD
