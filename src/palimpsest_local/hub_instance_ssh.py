"""SSH into the composed root of a Hub `oci-root` instance. A PLAN ONLY: no server has been run.

Images usually ship no SSH server, so the carrier supplies a static one under the reserved
directory and PID 1 starts it after the root switch. A login therefore lands in the same `/` the
workload runs in.

* Key: only the Nova key pair's public keys, from the instance's own metadata. Never a password.
* User: the image's `root`. PID 1 does not edit the image's account files, so an image without a
  root account gets no SSH and a console line saying so.
* Shell: the image's own. When the image has none, the carrier's BusyBox is forced and a banner
  says that it is not part of the image.
* Host key: generated on first boot, kept on the state partition across reboots, and printed on
  the console so that a client can pin it.
* Failure never fails the instance: the workload starts regardless and the console says why.

The argument vector targets a static Dropbear (`-s` no passwords, `-D` key directory, `-c` forced
command). Which server and version the carrier pins is an open decision; the options are unverified
against a real binary. Stdlib only.
"""

from __future__ import annotations

import os
import subprocess

try:
    from . import hub_instance_root as root
except ImportError:  # pragma: no cover - flat files in the carrier
    import hub_instance_root as root

TOOLS = root.CARRIER_VIEW + "/pal/bin"
SERVER = TOOLS + "/dropbear"
KEYGEN = TOOLS + "/dropbearkey"
BUSYBOX = TOOLS + "/busybox"
DIRECTORY = root.STATE + "/ssh"
HOST_KEY = DIRECTORY + "/host_ed25519"
PORT = 22
BANNER = "This shell is the Palimpsest carrier's BusyBox. It is not part of the image.\n"


def root_account(passwd: str | None) -> list[str] | None:
    for line in (passwd or "").splitlines():
        entry = line.split(":")
        if len(entry) == 7 and entry[0] == "root" and entry[2] == "0":
            return entry
    return None


def plan(keys: list[str], passwd: str | None, executable=lambda path: os.access(path, os.X_OK)) -> dict:
    """What to start, or why not. Pure: `executable` answers for paths in the composed root."""
    if not keys:
        return {"available": False, "reason": "no_key_pair"}
    account = root_account(passwd)
    if account is None:
        return {"available": False, "reason": "image_has_no_root_account"}
    shell = account[6] or "/bin/sh"
    argv = [SERVER, "-F", "-E", "-s", "-p", str(PORT), "-r", HOST_KEY, "-D", DIRECTORY]
    if shell.startswith("/") and executable(shell):
        return {"available": True, "argv": argv, "shell": "image", "path": shell}
    # The forced command keeps `ssh host command` working through BusyBox's own shell.
    forced = BUSYBOX + ' sh -c \'if [ -n "$SSH_ORIGINAL_COMMAND" ]; then exec ' + BUSYBOX
    forced += ' sh -c "$SSH_ORIGINAL_COMMAND"; else cat ' + DIRECTORY + "/banner; exec " + BUSYBOX + " sh -l; fi'"
    return {"available": True, "argv": argv + ["-c", forced], "shell": "carrier-busybox", "path": BUSYBOX}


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


def start(keys: list[str], *, console, run=None, spawn=None, read=None) -> int | None:
    """Start the server in the composed root. Returns its pid, or None with a console reason."""
    run = run if run is not None else root.run_tool
    spawn = spawn if spawn is not None else _spawn

    def read_text(path):
        try:
            with open(path, encoding="utf-8", errors="replace") as stream:
                return stream.read(1024 * 1024)
        except OSError:
            return None

    read = read if read is not None else read_text
    try:
        chosen = plan(keys, read("/etc/passwd"))
        if not chosen["available"]:
            console("ssh", available=0, reason=chosen["reason"])
            return None
        os.makedirs(DIRECTORY, mode=0o700, exist_ok=True)
        root.write_private(DIRECTORY + "/authorized_keys", ("\n".join(keys) + "\n").encode())
        root.write_private(DIRECTORY + "/banner", BANNER.encode(), 0o644)
        if not os.path.lexists(HOST_KEY):
            run([KEYGEN, "-t", "ed25519", "-f", HOST_KEY], timeout=60)
        public = public_host_key(run([KEYGEN, "-y", "-f", HOST_KEY]))
        if public is None:
            console("ssh", available=0, reason="host_key_unreadable")
            return None
        pid = spawn(chosen["argv"])
        console("ssh", available=1, user="root", port=PORT, shell=chosen["shell"])
        console("ssh-host-key", fingerprint=root.key_fingerprint(public), key=public)
        return pid
    except (OSError, root.BootError, subprocess.SubprocessError):
        console("ssh", available=0, reason="server_start_failed")
        return None


def _spawn(argv: list[str]) -> int:  # pragma: no cover - needs the carrier's server binary
    process = subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True
    )
    return process.pid
