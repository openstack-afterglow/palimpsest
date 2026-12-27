#!/usr/bin/env python3
"""Run on the dedicated worker VM as root through the operator's guest transport."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
from pathlib import Path
from uuid import UUID

from build_autoscale import STORAGE, Unsafe, atomic, storage_line, sync_directory


class Guest:
    def __init__(self, config, scratch_bytes, tmpfs_gib, image_gib):
        """Sizes always come from the caller: the scaler, or the globals it generated for the Kolla role."""
        self.c = config
        self.scratch, self.ram_sizes = scratch_bytes, (tmpfs_gib, image_gib)
        self.work = Path(config["work_path"])
        self.control = Path(config["control_path"])
        self.mode = self.control / "mode"
        self.hold = self.control / "hold"
        self.journal = self.control / "journal" / "worker.json"

    def cmd(self, *args, timeout=45):
        result = subprocess.run(args, capture_output=True, check=False, timeout=timeout, text=True)
        if result.returncode:
            raise Unsafe("guest command failed")
        return result.stdout

    def docker(self, *args, timeout=45):
        return self.cmd(*self.c["docker"], *args, self.c["container"], timeout=timeout)

    def inspect(self):
        (state,) = json.loads(self.docker("inspect"))
        return state

    def stopped_container(self):
        try:
            return not self.inspect()["State"]["Running"]
        except Unsafe:
            # During a shrink the old RAM profile may block Docker at boot.
            # The installation requires live-restore off on this dedicated VM.
            return self.cmd("systemctl", "show", "-p", "ActiveState", "--value", self.c["docker_service"]).strip() in {
                "inactive",
                "failed",
            }

    def journal_state(self):
        value = json.loads(self.journal.read_bytes())
        phase, channel, sequence = (value[key] for key in ("phase", "channel", "sequence"))
        if str(UUID(channel)) != channel or type(sequence) is not int or sequence <= 0:
            raise Unsafe("guest journal identity is invalid")
        return {"phase": phase, "channel": channel, "sequence": sequence}

    def verify_storage(self, mode):
        medium = STORAGE[mode]
        if (
            self.mode.read_text().split()[:1] != [medium]
            or (self.work / ".palimpsest-mode").read_text().strip() != medium
        ):
            raise Unsafe("guest scratch mode mismatch")
        info = json.loads(self.cmd("findmnt", "-J", "-T", str(self.work), "-o", "TARGET,SOURCE,FSTYPE"))["filesystems"]
        (entry,) = info
        if medium == "ram":
            if (
                entry["target"] != str(self.work)
                or entry["fstype"] != "ext4"
                or not entry["source"].startswith("/dev/loop")
            ):
                raise Unsafe("expected an ext4 loop mount at the worker path")
            ram = Path(self.c["ram_path"])
            backing = self.cmd("losetup", "--noheadings", "--output", "BACK-FILE", entry["source"]).strip()
            ram_fs = json.loads(self.cmd("findmnt", "-J", "-T", str(ram), "-o", "TARGET,FSTYPE"))["filesystems"]
            if backing != str(ram / "work.img") or ram_fs != [{"target": str(ram), "fstype": "tmpfs"}]:
                raise Unsafe("loop backing is not on the configured RAM mount")
        elif entry["fstype"] in ("tmpfs", "ramfs") or entry["source"].startswith("/dev/loop"):
            raise Unsafe("small scratch is not on disk")
        if shutil.disk_usage(self.work).free < self.scratch:
            raise Unsafe("insufficient mounted scratch space")
        return {"storage": medium}

    def status(self, mode):
        container = self.inspect()
        env = dict(item.split("=", 1) for item in container["Config"]["Env"])
        value = {
            **self.journal_state(),
            **self.verify_storage(mode),
            "running": bool(container["State"]["Running"]),
            "held": self.hold.exists(),
            "memory_bytes": container["HostConfig"]["Memory"],
            "scratch_bytes": int(env.get("PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES", "0")),
            "capacity": env.get("PALIMPSEST_HUB_BUILD_WORKER_CAPACITY"),
        }
        return value

    def drain(self, action, mode):
        rollback = action == "rollback-stop"
        if rollback and not self.hold.exists():
            raise Unsafe("missing hold during rollback")
        if not rollback:
            self.verify_storage(mode)
        fd = os.open(self.control / "gate.lock", os.O_RDONLY | os.O_NOFOLLOW)
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {"busy": True}
            state = self.journal_state()
            if state["phase"] != "idle":
                return {"busy": True}
            try:
                container = self.inspect()
            except Unsafe:
                if rollback and self.stopped_container():
                    return {**state, "running": False, "held": True}
                raise
            running = container["State"]["Running"]
            if running:
                env = set(container["Config"]["Env"])
                control_mount = [m for m in container["Mounts"] if m["Source"] == str(self.control) and m["RW"]]
                if len(control_mount) != 1 or (
                    "PALIMPSEST_HUB_BUILD_WORKER_CONTROL_PATH=" + control_mount[0]["Destination"] not in env
                ):
                    raise Unsafe("refusing to stop a worker without the shared gate")
            atomic(self.hold, b"hold\n")
            if running:
                self.docker("stop", "--time", "20")
            stopped = not self.inspect()["State"]["Running"]
            if not stopped or self.journal_state() != state:
                if not rollback:
                    if stopped:
                        self.docker("start")
                    self.hold.unlink(missing_ok=True)
                    sync_directory(self.control)
                return {"busy": True}
            return {**state, "running": False, "held": True}
        finally:
            os.close(fd)

    def prepare(self, mode):
        if not self.hold.exists():
            raise Unsafe("storage change requires a persistent worker hold")
        layout = storage_line(mode, *self.ram_sizes)
        # A repeated prepare after a successful reconfigure is read-only.
        if self.mode.read_text() == layout:
            try:
                value = self.verify_storage(mode)
                self.inspect()
                return value
            except (OSError, Unsafe):
                pass
        if self.journal_state()["phase"] != "idle" or not self.stopped_container():
            raise Unsafe("managed storage switch requires an idle stopped worker")
        self.cmd("systemctl", "stop", self.c["storage_service"], timeout=180)
        atomic(self.mode, layout.encode())
        self.cmd("systemctl", "start", self.c["storage_service"], timeout=180)
        self.cmd("systemctl", "start", self.c["docker_service"], timeout=180)
        return self.verify_storage(mode)

    def run(self, action, mode):
        if action == "verify-storage":
            return self.verify_storage(mode)
        if action == "status":
            return self.status(mode)
        if action in ("drain", "rollback-stop"):
            return self.drain(action, mode)
        if action == "prepare":
            return self.prepare(mode)
        if action == "cancel-drain":
            if not self.hold.exists():
                return {"held": False}
            self.verify_storage(mode)
            if not self.inspect()["State"]["Running"]:
                self.docker("start")
            self.hold.unlink(missing_ok=True)
            sync_directory(self.control)
            return {"held": False}
        if action == "release":
            self.verify_storage(mode)
            self.hold.unlink(missing_ok=True)
            sync_directory(self.control)
            return {"held": False}
        raise Unsafe("unsupported guest action")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("config", type=Path)
    parser.add_argument("action")
    parser.add_argument("mode", choices=STORAGE)
    for name in ("scratch_bytes", "tmpfs_gib", "image_gib"):
        parser.add_argument(name, type=int)
    args = parser.parse_args()
    guest = Guest(json.loads(args.config.read_bytes()), args.scratch_bytes, args.tmpfs_gib, args.image_gib)
    print(json.dumps(guest.run(args.action, args.mode)))


if __name__ == "__main__":
    main()
