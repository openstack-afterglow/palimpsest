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
  on the first boot. Later boots replace only the lines PID 1 wrote itself: what the user added stays.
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

import os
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
# The key lines PID 1 itself wrote to authorized_keys at the last boot: what it may remove again.
NOVA_KEYS = "nova_keys"
# As much of authorized_keys as PID 1 reads; a longer file cannot be proven free of a key.
KEYS_LIMIT = 1024 * 1024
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
    if not home.startswith("/") or any(part in ("..", ".") for part in home.split("/")) or "\x00" in home:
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


def _text(lines: list[str]) -> bytes:
    return ("\n".join(lines) + "\n").encode()


def _blanked(line: str) -> bool:
    """A line `_blank` left behind: nothing but `#`, as long as a key line."""
    return len(line) >= 40 and not line.strip("#")


def _present(path: str) -> list[str] | None:
    """Every stripped, non-empty line of `path`; None unless the whole file could be read."""
    try:
        if os.lstat(path).st_size > KEYS_LIMIT:
            return None
    except OSError:
        return None
    text = supervisor.read_text(path, limit=KEYS_LIMIT, follow=False)
    return None if text is None else [line.strip() for line in text.splitlines() if line.strip()]


def _blank(path: str, lines: set[str]) -> None:
    """Overwrite in place every line of `path` that is one of `lines` with `#` characters.

    For a volume without a free block: a new file cannot be written and renamed there, but bytes
    in blocks the file already has can be replaced. The file keeps its length and the line
    becomes a comment to the server; a write that is cut short leaves a line that is no key.
    Raises OSError; the caller reads the file again and believes only what it finds.
    """
    wanted = {line.encode() for line in lines}
    fd = os.open(path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        information = os.fstat(fd)
        if not stat.S_ISREG(information.st_mode) or information.st_size > KEYS_LIMIT:
            raise OSError("authorized_keys is not a bounded regular file")
        content = b""
        while len(content) <= KEYS_LIMIT:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            content += chunk
        offset = 0
        for line in content.split(b"\n"):
            if line.strip() in wanted:
                view, position = memoryview(b"#" * len(line)), offset
                while view:
                    count = os.pwrite(fd, view, position)
                    view, position = view[count:], position + count
            offset += len(line) + 1
        os.fsync(fd)
    finally:
        os.close(fd)


def install_keys(home: str, keys: list[str], *, prefix: str = "", record: str | None = None, warn=None) -> str:
    """Put the Nova keys into root's authorized_keys; never through an image symlink.

    PID 1 manages only the Nova keys. `record` is a file on the state partition that lists the
    lines it wrote: every line of its own that can be in authorized_keys is in the record.

    * no record (first boot): the file becomes exactly the Nova keys, then the record is
      written. A file the image ships is replaced: an image does not bring its own login. A
      boot that is cut between the two writes has no record and does the same again.
    * record present (reboot): the lines of the record are taken out, the current Nova keys are
      put first, and every other line stays. Keys and options the user added over SSH survive.

    A reboot changes two files, and either write can fail (a full or read-only volume) or be cut
    by a power loss. The order keeps the record a superset of the managed lines at every point:

    1. if Nova lists a key the record does not have, the record becomes old and new keys;
    2. authorized_keys is replaced (new file, rename);
    3. the record shrinks to the current keys.

    Whatever stops this, the next boot finds every line that was ever written in the record and
    finishes the change; a key is never mistaken for one the user added. When 1 fails, no new
    key is added in 2. When 2 fails, the lines of keys that Nova no longer lists are overwritten
    in place (`_blank`), which needs no free block. The file is then read again: if such a line
    is still there, or the file cannot be read, this raises `REVOKED_UNPROVEN` and the caller
    must not start the server. Otherwise the keys of the last boot stay (`ssh-keys updated=0`),
    which is how the user of a full volume gets in to free space.

    Dropbear refuses the file unless the home, `.ssh` and the file belong to root and are not
    writable by group or others, so those modes are set here.
    """
    warn = warn if warn is not None else (lambda event, **fields: None)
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
            os.chmod(path, 0o700)
        elif mode & 0o022:
            os.chmod(path, mode & ~0o022)
    written = supervisor.read_text(record, follow=False) if record is not None else None
    if written is None:
        root.write_private(target, _text(keys))
        if record is not None:
            root.write_private(record, _text(keys))
        return target
    managed = list(dict.fromkeys(line.strip() for line in written.splitlines() if line.strip()))
    known, revoked = set(managed), set(managed) - set(keys)
    grown = True
    if not set(keys) <= known:
        try:
            root.write_private(record, _text(keys + [line for line in managed if line not in keys]))
            known |= set(keys)
        except OSError:
            grown = False  # Nothing that the record does not name may be added now.
    present = (supervisor.read_text(target, limit=KEYS_LIMIT, follow=False) or "").splitlines()
    lines = [key for key in keys if key in known]
    lines += [line for line in present if line.strip() and line.strip() not in known and not _blanked(line.strip())]
    try:
        root.write_private(target, _text(lines))
    except OSError:
        if not os.path.isfile(target):
            raise
        if revoked:
            try:
                _blank(target, revoked)
            except OSError:
                pass
        left = _present(target)
        if left is None or revoked & set(left):
            root.fail(REVOKED_UNPROVEN)
        warn("ssh-keys", updated=0, **({"revoked": "removed"} if revoked else {}))
        return target
    if not grown:
        warn("ssh-keys", updated=0, record=0)
    elif managed != keys:
        try:
            root.write_private(record, _text(keys))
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
