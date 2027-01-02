"""What every campaign shares: the ledger, the guest protocol, admission and the builder VM."""

import base64
import binascii
import json
import os
import re
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor, wait

from .cloud import Stop, WindowEnd

SENTINEL = re.compile(r"B1RESULT ([A-Za-z0-9+/=]+)")
BUILD_GIB, BOOT_GIB, STORE_GIB = 40, 20, 12
ADMIT_TRIES, ADMIT_WAIT_S = 12, 300
HOLD_S = 15  # how often a paused campaign looks whether it may go on
DELETE_TRIES, FINAL_TRIES, DELETE_WAIT_S = 4, 20, 30
CLEANUP_S = 1800  # end of the approved time that is kept free for deleting
STEP_S = 2700  # least time a step may start with, cleanup included
# The only torch input of every CPU build; the hash pins it.
WHEEL = (
    "https://download-r2.pytorch.org/whl/cpu/torch-2.8.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl"
    "#sha256=cb9a8ba8137ab24e36bf1742cb79a1294bd374db570f09fc15a5e1318160db4e"
)


def brief(error, limit=500):
    return f"{type(error).__name__}: {error}"[:limit]


class Campaign:
    PACKAGES = {}  # guest action -> apt packages cloud-init installs before it

    def __init__(self, cloud, out, *, end, guest, base_image, argv=(), clock=time.time, monotonic=time.monotonic,
                 sleep=time.sleep):  # fmt: skip
        self.cloud, self.out, self.end, self.guest = cloud, out, end, guest
        self.base_image, self.argv = base_image, list(argv)
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.lock, self.pending = threading.Lock(), []

    def rec(self, event, **fields):
        row = {"event": event, "marker": self.cloud.marker, "time_ns": time.time_ns(), **fields}
        with self.lock, (self.out / "ledger.jsonl").open("a") as stream:
            print(json.dumps(row, sort_keys=True), file=stream, flush=True)
            os.fsync(stream.fileno())

    def deadline(self, seconds):
        remaining = self.end - CLEANUP_S - self.clock()
        if remaining <= 0:
            raise TimeoutError("measurement deadline; begin cleanup")
        return min(seconds, remaining)

    def pause(self, seconds):
        """Sleep in short pieces so that a stop request ends the wait."""
        while seconds > 0 and not self.cloud.stopping:
            self.sleep(min(seconds, 5))
            seconds -= 5

    def hold(self, **at):
        """Wait between repetitions while a file named PAUSE is in the output directory. A pause is not a failure."""
        flag = self.out / "PAUSE"
        if self.cloud.stopping or not flag.exists():
            return
        begun = self.monotonic()
        self.rec("paused", **at)
        while flag.exists() and not self.cloud.stopping and self.clock() < self.end:
            self.pause(HOLD_S)
        self.rec("resumed", **at, seconds=self.monotonic() - begun, released=not flag.exists())

    def require(self, seconds):
        if self.cloud.stopping:
            raise Stop("interrupted")
        if self.end - self.clock() < seconds:
            raise WindowEnd("not enough approved time left")

    def create(self, kind, *args, **kwargs):
        """The only way to create a volume, snapshot or VM: never while stopping, never late in the window."""
        self.require(0)
        self.deadline(0)
        return getattr(self.cloud, kind)(*args, **kwargs)

    def parallel(self, work, items, workers=None):
        """Run `work` for all items at once, or `workers` at a time. The workers have ended when this returns."""
        self.pending = []
        with ThreadPoolExecutor(workers or len(items)) as pool:
            for item in items:
                self.pending.append(pool.submit(work, item))
            return [future.result() for future in self.pending]

    def remove(self, sid):
        try:
            self.cloud.delete_server(sid)
        except Exception as error:
            self.rec("delete_failed", server=sid, error=brief(error, 300))

    def drain(self, key=None, tries=DELETE_TRIES):
        """Delete all VMs of this run, or of one step, however many deletes fail. Returns those that remain."""
        left, begun = ["unknown"], self.monotonic()
        for n in range(tries):
            if n and self.monotonic() - begun > CLEANUP_S:
                break
            if n:
                self.sleep(DELETE_WAIT_S)
            try:
                left = self.cloud.owned_servers(key)
                if left:
                    self.parallel(self.remove, left)  # one slow delete must not hold up the others
                left = self.cloud.owned_servers(key)
            except Exception as error:
                self.rec("listing_failed", error=brief(error, 300))
                left = left or ["unknown"]
                continue
            if not left:
                return []
        return left

    def clear(self, key=None):
        """No further step may start while a VM of an earlier one still runs."""
        if left := self.drain(key):
            raise Stop(f"VMs could not be deleted: {left}")

    def sweep(self):
        """Last action of every run: delete all VMs and name everything that stays. Returns the remaining VMs."""
        wait(self.pending)
        self.drain(tries=FINAL_TRIES)
        self.sleep(DELETE_WAIT_S)  # a create call that failed here may still have reached Nova
        servers, kept = self.drain(), {}
        for kind in ("volumes", "snapshots", "images"):
            try:
                kept[kind] = getattr(self.cloud, "owned_" + kind)()
            except Exception as error:
                kept[kind] = "unknown: " + brief(error, 300)
        self.rec("remaining", servers=servers, **kept)
        return servers

    def admit(self, seconds=STEP_S, **need):
        """Wait until the step fits quota and health, and only while enough approved time is left."""
        for n in range(ADMIT_TRIES):
            self.require(seconds)
            try:
                check = self.cloud.preflight(**need)
            except Exception as error:  # quota taken by other users, API timeout, health probe
                self.rec("admission_wait", attempt=n + 1, error=brief(error, 300))
                self.pause(ADMIT_WAIT_S)
                continue
            self.require(seconds)  # the health probe itself may have waited
            return check
        raise Stop(f"admission refused {ADMIT_TRIES} times")

    def user_data(self, cfg):
        body = {
            "write_files": [
                {"path": "/opt/b1-input.json", "content": json.dumps(cfg), "permissions": "0600"},
                {"path": "/opt/b1-guest.py", "content": self.guest, "permissions": "0600"},
            ],
            "runcmd": [["python3", "/opt/b1-guest.py"]],
        }
        if cfg["arm"] in self.PACKAGES:
            body.update(package_update=True, packages=self.PACKAGES[cfg["arm"]])
        return base64.b64encode(("#cloud-config\n" + json.dumps(body)).encode()).decode()

    def result(self, server, cfg, seconds):
        """The guest's own report, read from its serial console. No SSH and no credentials enter the VM."""
        limit = self.monotonic() + self.deadline(seconds)
        while self.monotonic() < limit:
            if self.cloud.stopping:
                raise Stop("interrupted")
            row = None
            for match in SENTINEL.finditer(self.cloud.console(server)):
                try:
                    row = json.loads(zlib.decompress(base64.b64decode(match[1], validate=True)))
                    break
                except (binascii.Error, zlib.error, ValueError):
                    continue  # damaged or half-printed copy
            if row:
                if row["nonce"] != cfg["nonce"] or row["arm"] != cfg["arm"]:
                    raise RuntimeError("nonce mismatch")
                if not row["ok"]:
                    detail = f"{row['error']} {row.get('tool', '')} {row.get('detail', '')}"
                    raise RuntimeError(f"guest failed: {detail}"[:380])
                return row
            self.sleep(3)
        raise TimeoutError("no guest result: " + cfg["arm"])

    def build(self, name, cfg, boot, target, seconds):
        """Run one build action in a fresh builder VM and delete that VM. The built volume stays."""
        cfg = {**cfg, "nonce": uuid.uuid4().hex, "target": target}
        server, _, _ = self.create("server", name, self.user_data(cfg), [boot], begin=self.monotonic(), builder=True)
        limit = self.monotonic() + self.deadline(900)
        # A cloned root must not be attached before Linux chose its own root filesystem.
        while "B1ATTACH " + cfg["nonce"] not in self.cloud.console(server):
            if self.cloud.stopping:
                raise Stop("interrupted")
            if self.monotonic() > limit:
                raise TimeoutError("builder did not request its volume")
            self.sleep(3)
        self.cloud.attach(server, target)
        row = self.result(server, cfg, seconds)
        self.cloud.delete_server(server)
        return row

    def save_consoles(self, key):
        try:
            for sid in self.cloud.owned_servers(key):
                self.save_console(key, sid)
        except Exception as error:
            self.rec("listing_failed", error=brief(error, 300))

    def save_console(self, key, sid):
        try:
            (self.out / f"console-{key}-{sid[:8]}.txt").write_text(self.cloud.console(sid) or "")
        except Exception as error:
            self.rec("console_unavailable", key=key, error=str(error)[:200])
