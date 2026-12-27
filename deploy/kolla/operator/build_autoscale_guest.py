#!/usr/bin/env python3
"""Run on the dedicated worker VM as root through the operator's guest transport.

Files in the control directory, which is on the VM's persistent disk:
  mode                  scratch layout, read by palimpsest-build-ram at boot
  hold                  the worker claims nothing while this exists; names the scaler transition that owns it
  gate.lock             held shared by the worker during each job or probe, exclusively here to stop it
  operation.lock        one run of this helper at a time
  role.lock             exists while the Kolla role stops, replaces or removes the container; names that run.
                        Taken and compared with `hold` under operation.lock, so a drain and the role exclude each other
  probe.json            the worker's answer to the challenge in `hold`
  channel, journal/     the worker's claim identity and journal

An answer {"busy": REASON} means that nothing is wrong, ask again. {"refused": REASON} proves, unlike a failed
command, that the VM was reached.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import time
from pathlib import Path
from uuid import UUID

from build_autoscale import STORAGE, Blocked, Unsafe, atomic, storage_line, sync_directory

# Remote ends of Ansible modules, with and without pipelining.
ANSIBLE = re.compile(r"AnsiballZ_|ansible-tmp-|BECOME-SUCCESS-|python[0-9.]* && sleep 0")
MOVED = "worker.json.moved"


class Busy(Exception):
    pass


class RoleBusy(Busy):
    def __init__(self, receipt):
        super().__init__(receipt["busy"])
        self.receipt = receipt


class Guest:
    def __init__(self, config, transition="", scratch_bytes=0, tmpfs_gib=0, image_gib=0):
        """Sizes always come from the caller: the scaler, or the globals it generated for the Kolla role."""
        self.c, self.transition = config, transition
        self.scratch, self.ram_sizes = scratch_bytes, (tmpfs_gib, image_gib)
        self.work = Path(config["work_path"])
        self.control = Path(config["control_path"])
        self.mode = self.control / "mode"
        self.hold = self.control / "hold"
        self.role = self.control / "role.lock"
        self.journal = self.control / "journal" / "worker.json"

    def cmd(self, *args, timeout=45):
        result = subprocess.run(args, capture_output=True, check=False, timeout=timeout, text=True, errors="replace")
        if result.returncode:
            raise Unsafe(f"{Path(args[0]).name} failed on the worker VM")
        return result.stdout

    # Container and process state

    def inspect(self):
        """The worker container, or None only if Docker answered that it does not exist."""
        name = self.c["container"]
        listed = self.cmd(*self.c["docker"], "ps", "--all", "--no-trunc", "--format", "{{.ID}} {{.Names}}")
        matches = [line.split(" ", 1)[0] for line in listed.splitlines() if name in line.split(" ", 1)[1].split(",")]
        if not matches:
            return None
        (container,) = json.loads(self.cmd(*self.c["docker"], "inspect", "--type", "container", matches[0]))
        return container

    def worker_alive(self, directory=None):
        """The worker locks its journal for its whole life, whatever Docker can tell about it."""
        try:
            fd = os.open((directory or self.journal.parent) / "worker.lock", os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
        finally:
            os.close(fd)

    def stopped(self):
        """(stopped, container absent). During a shrink the old RAM profile may keep Docker from starting at boot."""
        try:
            container = self.inspect()
        except Unsafe:
            state = self.cmd("systemctl", "show", "-p", "ActiveState", "--value", self.c["docker_service"]).strip()
            if state not in ("inactive", "failed"):
                raise
            return not self.worker_alive(), False
        running = container is not None and container["State"]["Running"]
        return not running and not self.worker_alive(), container is None

    def remote_work(self):
        """Is an Ansible task other than the one running this helper still active here?"""
        processes = {}
        for line in self.cmd("ps", "-eo", "pid=,ppid=,args=").splitlines():
            pid, parent, args = [*line.split(None, 2), ""][:3]
            processes[int(pid)] = int(parent), args
        own, pid = set(), os.getpid()
        while pid in processes and pid not in own:
            own.add(pid)
            pid = processes[pid][0]
        return any(ANSIBLE.search(args) for pid, (_, args) in processes.items() if pid not in own)

    # Durable state

    def owner(self):
        """The transition owning the hold; None without a hold, "" for one that was placed by hand."""
        try:
            value = self.hold.read_text()
        except FileNotFoundError:
            return None
        try:
            owner = json.loads(value)["transition"]
            return owner if isinstance(owner, str) else ""
        except (ValueError, KeyError, TypeError):
            return ""

    def require_own_hold(self):
        if not self.transition or self.owner() != self.transition:
            raise Unsafe("the worker hold does not belong to this transition")

    def boot_id(self):
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()

    def role_record(self):
        """A blank record denotes a legacy or invalid lock, not permission to remove it."""
        try:
            record = json.loads(self.role.read_text())
        except FileNotFoundError:
            return None
        except ValueError:
            return {}
        if (
            isinstance(record, dict)
            and isinstance(record.get("token"), str)
            and record["token"]
            and type(record.get("created_at")) is int
            and record["created_at"] > 0
            and record.get("boot_id") == self.boot_id()
        ):
            return record
        return {}

    def role_status(self, record):
        if record is None:
            return {}
        if not record:
            return {
                "busy": "role.lock is from another boot or has no valid boot record; see docs/install.md",
                "stale_role_lock": True,
            }
        return {
            "busy": "a Kolla run is working on the worker container",
            "role_age": max(0, int(time.time()) - record["created_at"]),
        }

    def require_no_role(self):
        """Only the abandoned same-boot run of this hold's owner may be displaced (see remote_work())."""
        record = self.role_record()
        if record is None:
            return
        if record and self.transition and record["token"] == self.transition == self.owner():
            self.unlock_role(self.transition)
        else:
            raise RoleBusy(self.role_status(record))

    def lock_role(self, mode):
        """For the Kolla role: keep the scaler from draining until unlock_role, or fail because it already has."""
        owner = self.owner()
        if owner and owner != self.transition:
            raise Unsafe(f"A resize holds this build worker: {owner}")
        token = self.transition if owner else secrets.token_hex(16)
        record = self.role_record()
        if record is not None and not record:
            raise Unsafe(self.role_status(record)["busy"])
        if record and record["token"] != token:
            raise Unsafe(
                "another Kolla run works on this build worker; if it is dead, see role.lock in docs/install.md"
            )
        if self.scratch:
            # A resize may have finished since the run read its variables: they must describe this VM.
            self.verify_storage(mode)
            self.verify_control()
        if record is None:
            record = {"token": token, "boot_id": self.boot_id(), "created_at": int(time.time())}
            atomic(self.role, (json.dumps(record) + "\n").encode())
        return {"lock": token}

    def unlock_role(self, token):
        """Only the run that took the lock, whose token this is, may drop it. Repeating it is harmless."""
        record = self.role_record()
        if record is not None and not record:
            raise Unsafe(self.role_status(record)["busy"])
        if record and record["token"] == token:
            self.role.unlink()
            sync_directory(self.control)
        return {"lock": None}

    def journal_state(self):
        value = json.loads(self.journal.read_bytes())
        phase, channel, sequence = (value.get(key) for key in ("phase", "channel", "sequence"))
        pinned = (self.control / "channel").read_text().strip()
        if type(sequence) is not int or sequence <= 0 or channel != pinned or str(UUID(channel)) != channel:
            raise Unsafe("the worker journal is not the one handed over")
        return {"phase": phase, "channel": channel, "sequence": sequence}

    def mount(self, path, columns):
        found = json.loads(self.cmd("findmnt", "-J", "-T", str(path), "-o", columns))["filesystems"]
        (entry,) = found
        return entry

    def verify_control(self):
        entry = self.mount(self.control, "SOURCE,FSTYPE")
        if entry["fstype"] in ("tmpfs", "ramfs", "overlay") or entry["source"].startswith("/dev/loop"):
            raise Unsafe("the control directory is not on persistent storage")
        return self.journal_state()

    def verify_storage(self, mode):
        medium = STORAGE[mode]
        if (
            self.mode.read_text().split()[:1] != [medium]
            or (self.work / ".palimpsest-mode").read_text().strip() != medium
        ):
            raise Unsafe("guest scratch mode mismatch")
        entry = self.mount(self.work, "TARGET,SOURCE,FSTYPE")
        if medium == "ram":
            if (
                entry["target"] != str(self.work)
                or entry["fstype"] != "ext4"
                or not entry["source"].startswith("/dev/loop")
            ):
                raise Unsafe("expected an ext4 loop mount at the worker path")
            ram = Path(self.c["ram_path"])
            backing = self.cmd("losetup", "--noheadings", "--output", "BACK-FILE", entry["source"]).strip()
            if backing != str(ram / "work.img") or self.mount(ram, "TARGET,FSTYPE") != {
                "target": str(ram),
                "fstype": "tmpfs",
            }:
                raise Unsafe("loop backing is not on the configured RAM mount")
        elif entry["fstype"] in ("tmpfs", "ramfs") or entry["source"].startswith("/dev/loop"):
            raise Unsafe("small scratch is not on disk")
        if shutil.disk_usage(self.work).free < self.scratch:
            raise Unsafe("insufficient mounted scratch space")
        return {"storage": medium}

    # Actions

    def configure_check(self):
        self.require_own_hold()
        self.require_no_role()
        return {"held": True}

    def fenced(self):
        self.require_own_hold()
        stopped, absent = self.stopped()
        return {**self.journal_state(), "held": True, "running": not stopped, "absent": absent}

    def drain(self, mode):
        """Stop new claims at once and the worker as soon as its current job is finished."""
        self.require_no_role()
        owner = self.owner()
        if owner == "":
            raise Busy("the worker is held by an operator")
        if owner is None:
            self.verify_storage(mode)
            self.verify_control()
            # Durable before the first attempt: a stream of short jobs can no longer keep the worker busy.
            self.write_hold()
        return self.stop(settled=("idle",))

    def write_hold(self, challenge=None):
        value = {"transition": self.transition}
        atomic(self.hold, json.dumps(value | ({"challenge": challenge} if challenge else {})).encode() + b"\n")

    def stop(self, settled=("idle", "claim_pending")):
        """Stop the held worker. Once the drain has seen an idle journal, a pending claim can only be a probe,
        which a worker settles as empty when it starts again, also after a power loss in the middle of one.
        """
        self.require_own_hold()
        self.require_no_role()
        fd = os.open(self.control / "gate.lock", os.O_RDONLY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("the worker is finishing a job") from None
            if self.journal_state()["phase"] not in settled:
                raise Busy("the worker journal is not settled")
            if not self.stopped()[0]:
                container = self.inspect()
                if container is None:
                    raise Unsafe("a worker runs outside its container")
                if container["State"]["Running"]:
                    destinations = [
                        m["Destination"] for m in container["Mounts"] if m["Source"] == str(self.control) and m["RW"]
                    ]
                    env = container["Config"]["Env"]
                    if len(destinations) != 1 or (
                        f"PALIMPSEST_HUB_BUILD_WORKER_CONTROL_PATH={destinations[0]}" not in env
                    ):
                        raise Unsafe("refusing to stop a worker without the shared gate")
                    self.cmd(*self.c["docker"], "stop", "--time", "20", container["Id"])
            receipt = self.fenced()
            if receipt["running"]:
                raise Busy("the worker has not stopped")
            if receipt["phase"] not in settled:
                # It was settling its journal while starting. Let it finish; the hold keeps it from claiming.
                self.start()
                raise Busy("the worker journal is not settled")
            return receipt
        finally:
            os.close(fd)

    def start(self):
        """Start the existing container; False if there is none."""
        container = self.inspect()
        if container is None:
            return False
        if not container["State"]["Running"]:
            self.cmd(*self.c["docker"], "start", container["Id"])
        return True

    def unhold(self):
        self.hold.unlink(missing_ok=True)
        sync_directory(self.control)
        return {"held": False}

    def cancel(self):
        """Return the unchanged worker to service. Repeating it after a lost receipt changes nothing."""
        if not self.owner():
            return {"held": False}  # Finished before, or the drain never got as far as the hold.
        self.require_own_hold()
        self.require_no_role()
        if not self.start():
            return {"held": True, "absent": True}
        if not self.container_running():
            raise Blocked("worker container is not running after cancellation start; the hold remains")
        return self.unhold()

    def prepare(self, mode):
        self.require_own_hold()
        self.require_no_role()
        self.verify_control()
        layout = storage_line(mode, *self.ram_sizes)
        # A repeated prepare after a successful reconfigure is read-only.
        if self.mode.read_text() == layout:
            try:
                value = self.verify_storage(mode)
                self.inspect()
                return value
            except (OSError, Unsafe):
                pass
        self.stop()
        self.cmd("systemctl", "stop", self.c["storage_service"], timeout=180)
        atomic(self.mode, layout.encode())
        self.cmd("systemctl", "start", self.c["storage_service"], timeout=180)
        self.cmd("systemctl", "start", self.c["docker_service"], timeout=180)
        return self.verify_storage(mode)

    def health(self):
        """Observe any hold and the container without challenging readiness or displacing a role lock."""
        if role := self.role_status(self.role_record()):
            return role
        return {"held": self.owner() is not None, "running": self.container_running()}

    def container_running(self):
        try:
            container = self.inspect()
        except Unsafe:
            state = self.cmd("systemctl", "show", "-p", "ActiveState", "--value", self.c["docker_service"]).strip()
            if state not in ("inactive", "failed"):
                raise
            return False
        return container is not None and container["State"]["Running"]

    def status(self, mode):
        """Describe the worker; `ready` needs an answer to a challenge issued during this call.

        So the answering process ran in this boot, and because the container did not change during the call
        and only the container of this transition can see the challenge, in exactly that container.
        """
        container = self.inspect()
        if container is None:
            raise Unsafe("the worker container does not exist")
        held = self.owner()
        if held == self.transition != "":
            self.require_no_role()
            ready = self.probed(container)
        else:
            ready = False
        env = dict(item.split("=", 1) for item in container["Config"]["Env"])
        return {
            **self.journal_state(),
            **self.verify_storage(mode),
            "running": container["State"]["Running"],
            "held": held is not None,
            "ready": ready and env.get("PALIMPSEST_HUB_BUILD_WORKER_CAPACITY") == mode,
            "memory_bytes": container["HostConfig"]["Memory"],
            "scratch_bytes": int(env.get("PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES", "0")),
            "capacity": env.get("PALIMPSEST_HUB_BUILD_WORKER_CAPACITY"),
        }

    def probed(self, container):
        challenge = secrets.token_hex(16)
        self.write_hold(challenge)
        env = container["Config"]["Env"]
        deadline = time.monotonic() + self.c.get("probe_seconds", 45)
        while time.monotonic() < deadline:
            try:
                probe = json.loads((self.control / "probe.json").read_bytes())
            except (FileNotFoundError, ValueError):
                probe = {}
            if probe.get("challenge") == challenge:
                now, journal = self.inspect(), self.journal_state()
                return (
                    now is not None
                    and now["State"]["Running"]
                    and (now["Id"], now["State"]["StartedAt"]) == (container["Id"], container["State"]["StartedAt"])
                    and probe["channel"] == journal["channel"]
                    and probe["sequence"] <= journal["sequence"]
                    and f"PALIMPSEST_HUB_BUILD_WORKER_CAPACITY={probe['capacity']}" in env
                )
            time.sleep(0.5)
        return False

    def release(self, mode):
        if not self.owner():
            return {"held": False}  # A lost receipt: the worker may already have claimed.
        self.require_own_hold()
        self.require_no_role()
        if not self.status(mode)["ready"]:
            raise Busy("the worker is not ready")
        return self.unhold()

    def import_journal(self, legacy):
        """Offline: take the claim journal over from the unmanaged layout. See docs/install.md."""
        self.journal.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.close(os.open(self.control / "gate.lock", os.O_CREAT | os.O_RDONLY | os.O_NOFOLLOW, 0o600))
        self.move_journal(legacy / "worker.json", self.journal)
        atomic(self.control / "channel", (json.loads(self.journal.read_bytes())["channel"] + "\n").encode())
        return self.verify_control()

    def export_journal(self, legacy):
        """Offline: hand the claim journal back to the unmanaged layout."""
        self.move_journal(self.journal, legacy / "worker.json")
        return {"journal": str(legacy / "worker.json")}

    def move_journal(self, source, target):
        """Leave exactly one usable journal: a worker started on the old side halts instead of claiming."""
        self.require_no_role()
        if self.owner() is not None:
            raise Unsafe("the worker is held; finish the pending transition first")
        if not self.stopped()[0] or self.worker_alive(source.parent) or self.worker_alive(target.parent):
            raise Unsafe("stop the worker first")
        moved = source.with_name(MOVED)
        value = json.loads((source if source.exists() else moved).read_bytes())
        if value.get("phase") != "idle" or str(UUID(value["channel"])) != value["channel"]:
            raise Unsafe("the source journal is not idle")
        if target.exists():
            present = json.loads(target.read_bytes())
            if present.get("channel") != value["channel"] or present["sequence"] > value["sequence"]:
                raise Unsafe("the target already has another or a newer journal")
        elif not source.exists():
            raise Unsafe("the source journal was already moved elsewhere")
        if source.exists():
            atomic(target, json.dumps({key: value[key] for key in ("phase", "channel", "sequence")}).encode())
            os.replace(source, moved)
            sync_directory(source.parent)
        target.with_name(MOVED).unlink(missing_ok=True)
        sync_directory(target.parent)

    def run(self, action, mode):
        if action == "verify-storage":  # The Kolla role, before it starts the container.
            return {**self.verify_storage(mode), **self.verify_control()}
        if action == "role-status":  # Read the atomic marker even when a remote helper is busy.
            return self.role_status(self.role_record())
        actions = {
            "health": self.health,
            "held": lambda: {"held": bool(self.transition) and self.owner() == self.transition},
            "role-lock": lambda: self.lock_role(mode),
            "role-unlock": lambda: self.unlock_role(self.transition),
            "drain": lambda: self.drain(mode),
            "stop": self.stop,
            "fenced": self.fenced,
            "cancel": self.cancel,
            "prepare": lambda: self.prepare(mode),
            "configure-check": self.configure_check,
            "status": lambda: self.status(mode),
            "release": lambda: self.release(mode),
            "import-journal": lambda: self.import_journal(Path(mode)),
            "export-journal": lambda: self.export_journal(Path(mode)),
        }
        if action not in actions:
            raise SystemExit("unsupported guest action")
        # The caller may have given up on an earlier call whose remote end is still working.
        fd = os.open(self.control / "operation.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                if not action.startswith("role-") and (role := self.role_status(self.role_record())):
                    return role
                raise Busy("an earlier operation is still running on the worker VM") from None
            if not action.startswith("role-") and self.remote_work():
                if role := self.role_status(self.role_record()):
                    return role
                raise Busy("an Ansible task is still running on the worker VM")
            return actions[action]()
        except RoleBusy as exc:
            return exc.receipt
        except Busy as exc:
            return {"busy": str(exc)}
        except Blocked as exc:
            return {"blocked": str(exc)}
        except Unsafe as exc:
            return {"refused": str(exc)}
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            return {"refused": f"{action} failed: {type(exc).__name__}"}
        finally:
            os.close(fd)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("config", type=Path)
    parser.add_argument("action")
    parser.add_argument("mode", help="small or large; for import-journal and export-journal the unmanaged directory")
    for name in ("scratch_bytes", "tmpfs_gib", "image_gib"):
        parser.add_argument(name, type=int, nargs="?", default=0)
    parser.add_argument("transition", nargs="?", default="")
    args = parser.parse_args()
    if args.mode not in STORAGE and not args.action.endswith("-journal"):
        parser.error("mode must be small or large")
    config = json.loads(args.config.read_bytes())
    signal.alarm(config.get("operation_seconds", 900))  # A helper nobody waits for must end, too.
    guest = Guest(config, args.transition, args.scratch_bytes, args.tmpfs_gib, args.image_gib)
    try:
        answer = guest.run(args.action, args.mode)
        if args.action in ("role-lock", "role-unlock") and "lock" not in answer:
            raise Unsafe(answer.get("busy") or answer["refused"])  # Ansible looks at the exit status.
        print(json.dumps(answer))
    except Unsafe as exc:
        raise SystemExit(str(exc)) from None


if __name__ == "__main__":
    main()
