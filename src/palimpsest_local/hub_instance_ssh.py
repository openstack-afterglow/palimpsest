"""SSH into the composed root of a Hub `oci-root` instance.

Images usually ship no SSH server, so the carrier supplies one and PID 1 starts it after the root
switch. A login therefore lands in the same `/` the workload runs in.

The server is the pinned Ubuntu Dropbear 2022.83. It is dynamically linked, so it is started
directly with an ELF interpreter and library path set at build time under the reserved carrier
view. This also applies when Dropbear re-execs itself, without passing a loader environment to the
image's shell or commands. What that binary does decided the rules below:

* Key: only the Nova key pair's public keys, from the instance's own metadata. Never a password
  (`-s`). This Dropbear has no option for a key directory, so the keys are written to
  `<root's home>/.ssh/authorized_keys` in the upper layer, replacing a file the image ships
  on the first boot. Later boots manage those Nova key identities: other keys the user added stay.
  A key that Nova no longer lists is gone before the server starts, or the server is not started
  (`ssh available=0 reason=revoked_key_not_removed`): see `install_keys`.
* User: the image's `root`. PID 1 does not edit the image's account files, so an image without a
  root account gets no SSH and a console line saying so.
* Shell: the image's own. Dropbear runs every session and command through the account's shell and
  refuses a shell that `/etc/shells` does not list, so an image whose root has no usable, listed
  shell gets no SSH and a console line saying so. A carrier-provided fallback shell is not
  implemented: it needs a server that does not go through the account's shell.
* Host key: generated on first boot, kept on the state partition across reboots, and printed on
  the console so that a client can pin it.
* The console says `available=1` only after the server answered on its port with an SSH banner.
* Failure never fails the instance: the workload starts regardless and the console says why.

Stdlib only.
"""

from __future__ import annotations

import base64
import errno
import os
import re
import socket
import stat
import subprocess
import time

try:
    from . import hub_instance_root as root
    from . import hub_instance_supervisor as supervisor
except ImportError:  # pragma: no cover - flat files in the carrier
    import hub_instance_root as root
    import hub_instance_supervisor as supervisor

TOOLS = root.CARRIER_VIEW + "/pal/bin"
SERVER = TOOLS + "/dropbear"
KEYGEN = TOOLS + "/dropbearkey"
# The static BusyBox that stays usable in any image; PID 1 uses it, SSH sessions do not.
BUSYBOX = TOOLS + "/busybox"
DIRECTORY = root.STATE + "/ssh"
HOST_KEY = DIRECTORY + "/host_ed25519"
# The home and Nova keys that PID 1 has installed or is about to install.
NOVA_KEYS = "nova_keys"
# As much of authorized_keys as PID 1 reads; a longer file cannot be proven free of a key.
KEYS_LIMIT = 1024 * 1024
RECORD_LIMIT = 1024 * 1024
HOME_HEADER = b"home="
KEY_TYPES = frozenset(kind.encode() for kind in root.KEY_TYPES)
# One optional Dropbear options field, including quoted whitespace and escaped quotes.
OPTIONS = re.compile(rb'^(?:[^\s"\\]|\\.|"(?:[^"\\]|\\.)*")+\s+')
# A key that Nova no longer lists may still be in authorized_keys: the server is not started.
REVOKED_UNPROVEN = "revoked_key_not_removed"
PORT = 22
# What getusershell(3) offers when the image has no /etc/shells.
DEFAULT_SHELLS = ("/bin/sh", "/bin/csh")


def root_account(passwd: str | None) -> list[str] | None:
    for line in (passwd or "").splitlines():
        entry = line.split(":")
        if len(entry) == 7 and entry[0] == "root" and entry[2] == "0":
            return entry
    return None


def listed_shells(shells: str | None) -> tuple[str, ...]:
    if shells is None:
        return DEFAULT_SHELLS
    return tuple(line.strip() for line in shells.splitlines() if line.strip().startswith("/"))


def plan(
    keys: list[str], passwd: str | None, shells: str | None = None, executable=lambda path: os.access(path, os.X_OK)
) -> dict:
    """What to start, or why not. Pure: `executable` answers for paths in the composed root."""
    if not keys:
        return {"available": False, "reason": "no_key_pair"}
    account = root_account(passwd)
    if account is None:
        return {"available": False, "reason": "image_has_no_root_account"}
    shell = account[6] or "/bin/sh"
    if not shell.startswith("/") or not executable(shell):
        return {"available": False, "reason": "image_has_no_usable_shell"}
    if shell not in listed_shells(shells):
        return {"available": False, "reason": "image_shell_not_listed"}
    home = account[5] or "/"
    if home_path(home) is None:
        return {"available": False, "reason": "image_root_home_invalid"}
    argv = [SERVER, "-F", "-E", "-s", "-m", "-p", str(PORT), "-r", HOST_KEY]
    return {"available": True, "argv": argv, "shell": "image", "path": shell, "home": home}


def public_host_key(output: str) -> str | None:
    """The `type base64` line of `dropbearkey -y`, validated like a Nova public key."""
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] in root.KEY_TYPES:
            try:
                return root.authorized_keys({"host": parts[0] + " " + parts[1]})[0]
            except root.BootError:
                return None
    return None


def home_path(home: str) -> str | None:
    parts = [part for part in home.split("/") if part]
    if not home.startswith("/") or any(part in ("..", ".") for part in parts) or any(c in home for c in "\r\n\x00"):
        return None
    return "/" + "/".join(parts)


def _text(lines: list[bytes]) -> bytes:
    return b"\n".join(lines) + b"\n"


def _blanked(line: bytes) -> bool:
    """A line `_blank` left behind: nothing but `#`, as long as a key line."""
    return len(line) >= 40 and not line.strip(b"#")


def _key_blob(line: bytes) -> bytes | None:
    """The identity that Dropbear uses, independent of options, comments and spacing."""
    line = line.lstrip()
    if not line or line.startswith(b"#"):
        return None
    fields = line.split(None, 2)
    if fields[0] not in KEY_TYPES:
        options = OPTIONS.match(line)
        if options is None:
            return None
        fields = line[options.end() :].split(None, 2)
    if len(fields) < 2 or fields[0] not in KEY_TYPES:
        return None
    token = re.sub(rb"[^A-Za-z0-9+/]", b"", fields[1].split(b"=", 1)[0])
    try:
        return base64.b64decode(token + b"=" * (-len(token) % 4), validate=True)
    except ValueError:
        return None


def _lines(content: bytes) -> list[bytes]:
    """Dropbear ends a line at a carriage return too, also a single one."""
    return re.split(rb"[\r\n]", content)


def _names(line: bytes, identities: set[bytes]) -> bool:
    """Whether Dropbear could read any of these keys out of `line`, whatever surrounds or interrupts it.

    Dropbear drops every character outside the base64 alphabet, `=` included, and starts a new line
    in the middle of one longer than its buffer. So this does not parse: it looks for the key's own
    characters. It also finds a key that is only mentioned in a comment, and that line goes as well.
    """
    letters = re.sub(rb"[^A-Za-z0-9+/]", b"", line)
    # Without the last, partial group, whose unused bits can be written in several ways.
    return any(base64.b64encode(blob[: len(blob) // 3 * 3]) in letters for blob in identities)


def _read_regular(fd: int, limit: int) -> bytes:
    information = os.fstat(fd)
    if not stat.S_ISREG(information.st_mode):
        raise OSError(errno.EINVAL, "not a regular SSH file")
    if information.st_size > limit:
        raise OSError(errno.EFBIG, "SSH file exceeds read limit")
    data = bytearray()
    while len(data) <= limit:
        chunk = os.read(fd, min(65536, limit + 1 - len(data)))
        if not chunk:
            if len(data) != information.st_size or len(data) != os.fstat(fd).st_size:
                raise OSError(errno.EIO, "incomplete or changing SSH file")
            return bytes(data)
        data += chunk
    raise OSError(errno.EFBIG, "SSH file exceeds read limit")


def _read_complete(path: str, limit: int) -> bytes | None:
    """None only for absence; errors, unsafe files and incomplete reads are not absence."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except FileNotFoundError:
        return None
    try:
        return _read_regular(fd, limit)
    finally:
        os.close(fd)


def _blank(path: str, revoked: set[bytes]) -> None:
    """Turn matching key lines into comments in place, without allocating a new file."""
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        content = _read_regular(fd, KEYS_LIMIT)
        offset = 0
        for line in _lines(content):
            if _names(line, revoked):
                view, position = memoryview(b"#" * len(line)), offset
                while view:
                    count = os.pwrite(fd, view, position)
                    if not count:
                        raise OSError(errno.EIO, "short SSH key overwrite")
                    view, position = view[count:], position + count
            offset += len(line) + 1
        os.fsync(fd)
    finally:
        os.close(fd)


def _record(home: str, keys: list[bytes]) -> bytes:
    return _text([HOME_HEADER + home.encode(), *keys])


def _record_keys(content: bytes, home: str) -> tuple[list[bytes], bool]:
    """Read the home-bound format, or migrate the old format (bare Nova key lines)."""
    first, _, rest = content.partition(b"\n")
    bound = first.startswith(HOME_HEADER)
    if not content.endswith(b"\n") or (bound and first != HOME_HEADER + home.encode()):
        root.fail(REVOKED_UNPROVEN)
    managed = list(dict.fromkeys(line for line in (rest if bound else content).split(b"\n") if line))
    for line in managed:
        try:
            if root.authorized_keys({"key": line.decode("ascii")})[0].encode() != line:
                root.fail(REVOKED_UNPROVEN)
        except (UnicodeError, root.BootError):
            root.fail(REVOKED_UNPROVEN)
    if not managed:  # A running server has never written an empty key ledger.
        root.fail(REVOKED_UNPROVEN)
    return managed, bound


def install_keys(home: str, keys: list[str], *, prefix: str = "", record: str | None = None, warn=None) -> str:
    """Install Nova keys without following image links or losing unrelated user keys.

    On a first boot, replace the image's file before creating a record. On a reboot, the
    record must cover the old and new identities before replacing authorized_keys; shrink it
    only after the replacement is durable. A failed read is never permission to replace a
    user's file. A failed replacement can leave it in place only if there are no revocations
    or a complete reread proves all revoked identities were removed.
    """
    home = home_path(home)
    if home is None:
        root.fail("ssh_home_unsafe")
    warn = warn if warn is not None else (lambda event, **fields: None)
    current = [key.encode() for key in keys]
    try:
        written = _read_complete(record, RECORD_LIMIT) if record is not None else None
    except OSError:
        root.fail(REVOKED_UNPROVEN)
    managed, bound = _record_keys(written, home) if written is not None else ([], False)
    directory = prefix + home.rstrip("/")
    walked = prefix
    for part in [item for item in home.split("/") if item] + [".ssh"]:
        walked += "/" + part
        if os.path.islink(walked) or (os.path.lexists(walked) and not os.path.isdir(walked)):
            root.fail("ssh_home_unsafe")
        if not os.path.lexists(walked):
            os.mkdir(walked, 0o700)
    target = directory + "/.ssh/authorized_keys"
    if os.path.islink(target) or (os.path.lexists(target) and not os.path.isfile(target)):
        root.fail("ssh_home_unsafe")
    for path in (directory or "/", directory + "/.ssh"):
        mode = os.stat(path).st_mode & 0o7777
        if path.endswith("/.ssh"):
            if mode != 0o700:  # Not needed is not attempted: the volume can be read-only.
                os.chmod(path, 0o700)
        elif mode & 0o022:
            os.chmod(path, mode & ~0o022)
    if written is None:
        root.write_private(target, _text(current))
        if record is not None:
            root.write_private(record, _record(home, current))
        return target

    known = {_key_blob(line) for line in managed}
    identities = {_key_blob(line) for line in current}
    revoked = known - identities
    try:
        content = _read_complete(target, KEYS_LIMIT)
    except OSError:
        if revoked:
            root.fail(REVOKED_UNPROVEN)
        warn("ssh-keys", updated=0)
        return target

    grown = True
    if not bound or not identities <= known:
        try:
            union = current + [line for line in managed if _key_blob(line) not in identities]
            root.write_private(record, _record(home, union))
            known |= identities
        except OSError:
            grown = False  # No new identity may be added or old identity forgotten.
    lines = [line for line in current if _key_blob(line) in known]
    lines += [
        line
        for line in _lines(content or b"")
        if line.strip() and _key_blob(line) not in known and not _names(line, revoked) and not _blanked(line.strip())
    ]
    try:
        root.write_private(target, _text(lines))
    except OSError:
        if not os.path.isfile(target):
            raise
        if any(_names(line, revoked) for line in _lines(content or b"")):
            try:
                # An overwrite that is not known to be on the disk can be undone by the next boot,
                # and reading it back would only show the page cache.
                _blank(target, revoked)
                left = _read_complete(target, KEYS_LIMIT)
            except OSError:
                root.fail(REVOKED_UNPROVEN)
            if left is None or any(_names(line, revoked) for line in _lines(left)):
                root.fail(REVOKED_UNPROVEN)
        warn("ssh-keys", updated=0, **({"revoked": "removed"} if revoked else {}))
        return target
    if not grown:
        warn("ssh-keys", updated=0, record=0)
    elif managed != current:
        try:
            root.write_private(record, _record(home, current))
        except OSError:
            warn("ssh-keys", updated=1, record=0)  # A superset: the next boot shrinks it.
    return target


def listening(pid: int, *, port: int = PORT, seconds: float = 10.0, clock=time) -> str | None:
    """None once the server answers with an SSH banner; otherwise why it is not available."""
    until = clock.time() + seconds
    while True:
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return "server_exited"
        except ChildProcessError:
            return "server_exited"
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=2) as connection:
                connection.settimeout(2)
                if connection.recv(4) == b"SSH-":
                    return None
        except OSError:
            pass
        if clock.time() >= until:
            return "server_not_listening"
        clock.sleep(0.2)


def start(keys: list[str], *, console, run=None, spawn=None, read=None, check=None, prefix: str = "") -> int | None:
    """Start the server in the composed root. Returns its pid, or None with a console reason."""
    run = run if run is not None else root.run_tool
    spawn = spawn if spawn is not None else _spawn
    check = check if check is not None else listening

    read = read if read is not None else supervisor.read_text
    try:
        chosen = plan(keys, read("/etc/passwd"), read("/etc/shells"))
        if not chosen["available"]:
            console("ssh", available=0, reason=chosen["reason"])
            return None
        os.makedirs(DIRECTORY, mode=0o700, exist_ok=True)
        os.chmod(DIRECTORY, 0o700)
        try:
            install_keys(chosen["home"], keys, prefix=prefix, record=DIRECTORY + "/" + NOVA_KEYS, warn=console)
        except root.BootError as error:
            if error.code != REVOKED_UNPROVEN:
                raise
            # Better no SSH than a login with a key that was withdrawn. The workload is not touched.
            console("ssh", available=0, reason=REVOKED_UNPROVEN)
            return None
        if not os.path.lexists(HOST_KEY):
            run([KEYGEN, "-t", "ed25519", "-f", HOST_KEY], timeout=60)
        if os.path.islink(HOST_KEY) or os.stat(HOST_KEY).st_mode & 0o077:
            console("ssh", available=0, reason="host_key_unsafe")
            return None
        public = public_host_key(run([KEYGEN, "-y", "-f", HOST_KEY]))
        if public is None:
            console("ssh", available=0, reason="host_key_unreadable")
            return None
        pid = spawn(chosen["argv"])
        reason = check(pid)
        if reason is not None:
            if reason != "server_exited":
                try:
                    os.kill(pid, 9)
                except OSError:
                    pass
            console("ssh", available=0, reason=reason)
            return None
        console("ssh", available=1, user="root", port=PORT, shell=chosen["path"])
        console("ssh-host-key", fingerprint=root.key_fingerprint(public), key=public)
        return pid
    except (OSError, root.BootError, subprocess.SubprocessError):
        console("ssh", available=0, reason="server_start_failed")
        return None


def _spawn(argv: list[str]) -> int:  # pragma: no cover - needs the carrier's server binary
    # The server's own log (logins, refusals; no secrets) goes to the console next to PID 1's lines.
    try:
        log = os.open("/dev/console", os.O_WRONLY | os.O_NOCTTY | os.O_CLOEXEC)
    except OSError:
        log = None
    try:
        process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=log if log is not None else subprocess.DEVNULL,
            start_new_session=True,
        )
    finally:
        if log is not None:
            os.close(log)
    return process.pid
