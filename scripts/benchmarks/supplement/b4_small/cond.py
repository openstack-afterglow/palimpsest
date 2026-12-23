"""The same operations started DURING a Ceph stall and started in CALM, to measure both conditions instead of whatever happened.

Ceph is only observed (`ceph status`); stalls are waited for, never provoked.
  stall = SLOW_OPS reported or any PG laggy at the last probe        calm = no stall seen for CALM_S
Operations: upload-now    golden volume -> Glance, on failure retry at once, at most 2 attempts (the policy used so far)
            upload-calm   start and retry only after the stall ended, at most 3 attempts (the policy the SRN predicts to be better)
            deploy-golden / deploy-layer   4 VMs at once from the prepared image / layer, up to the verified computation
            build-layer   fresh builder VM: pip install -> squashfs layer -> snapshot
The waiting time of upload-calm counts. Ceph is probed during every operation, so stalls that begin later are visible too.
A failed operation is an outcome. Usage: cond.py plan|run OUT REPS HOURS [EARLIER_OUT ...]   (a file named PAUSE holds new starts)
"""
import json
import os
import re
import runpy
import sys
import threading
import time
import uuid
from collections import Counter
from pathlib import Path

import cold
import small
from small import EXP, FLAVOR, ROOT, b4

OPS = ("upload-now", "upload-calm", "deploy-golden", "deploy-layer", "build-layer")
CONDS = ("stall", "calm")
CALM_S, CLEAR_S, WATCH_S, POLL_S, VMS = 300, 60, 30, 20, 4
UPLOAD_LIMIT_S, MAX_FAILURES = 5400, 40


def stalled(status):
    return "SLOW_OPS" in status["checks"] or any("laggy" in name for name in status["pgs"])


class Watch:
    """Ceph state over time. `probe` returns {"checks", "pgs"} or raises; an unknown state is neither stall nor calm."""

    def __init__(self, probe, monotonic, sleep):
        self.probe, self.monotonic, self.sleep = probe, monotonic, sleep
        self.last_stall, self.first_clear, self.episode, self.was = None, None, 0, False

    def look(self):
        try:
            now = stalled(self.probe())
        except Exception:  # noqa: BLE001 - losing the observation route must not decide anything
            self.first_clear = None
            return None
        if now:
            self.episode += not self.was
            self.first_clear = None
        elif self.first_clear is None:
            self.first_clear = self.monotonic()
        self.was = now
        return now

    def clear_for(self):
        return 0 if self.first_clear is None else self.monotonic() - self.first_clear

    def wait_clear(self, seconds, limit):
        end = self.monotonic() + limit
        while self.monotonic() < end:
            if self.look() is False and self.clear_for() >= seconds:
                return
            self.sleep(POLL_S)
        raise TimeoutError("the stall did not end in time")


class Cond(cold.Cold):
    def __init__(self, *a, prepared, watch, deploy_guest, source, **k):
        super().__init__(*a, ref=None, consumers=0, **k)
        self.watch, self.source, self.build_guest, self.deploy_guest = watch, source, self.guest, deploy_guest
        self.golden_image, self.build = prepared["image"], prepared["build"]
        self.template_store, self.store_snapshot = prepared["store"], prepared["snapshot"]

    def admit(self, c):
        """Admission takes seconds to minutes, so the Ceph state at the real start is recorded next to the chosen condition."""
        out = super().admit(c)
        self.rec("admitted", stalled=self.watch.look())
        return out

    def admit_cold(self):
        out = super().admit_cold()
        self.rec("admitted", stalled=self.watch.look())
        return out

    # -- operations: return a dict of extra fields, raise on failure
    def op_upload(self, key, tries, wait):
        if wait:
            self.watch.wait_clear(CLEAR_S, 7200)
        for attempt in range(1, tries + 1):
            begin, at_start = self.monotonic(), self.watch.was
            try:
                image = self.cloud.upload_once(self.source, key)
                self.rec("upload_attempt", id=key, attempt=attempt, ok=True, seconds=self.monotonic() - begin, stalled_at_start=at_start)
                self.cloud.delete_image(image, key)
                return {"attempts": attempt}
            except b4.Stop:
                raise
            except Exception as error:  # noqa: BLE001
                self.rec("upload_attempt", id=key, attempt=attempt, ok=False, seconds=self.monotonic() - begin,
                         stalled_at_start=at_start, error=f"{type(error).__name__}: {error}"[:300])
                self.cloud.drop_failed_image(key)
            if wait and attempt < tries:
                self.watch.wait_clear(CLEAR_S, 7200)
        raise RuntimeError(f"upload failed {tries} times")

    def op_deploy(self, number, path):
        self.guest, seen = self.deploy_guest, {}
        plain = self.rec

        def rec(event, **fields):
            if event == "batch_result":
                seen.update(fields)
            plain(event, **fields)

        self.rec = rec
        try:
            self.one({"round": number, "path": path, "c": VMS, "state": "cond"})
        finally:
            del self.rec
            self.guest, self.failed_vms, self.dead = self.build_guest, 0, 0
        if seen["failed"]:
            raise RuntimeError(f"{seen['failed']} of {VMS} VMs failed")
        return {"wall_s": seen["wall_s"]}

    def op_build(self, key):
        self.admit_cold()
        art, failed, begin = {}, None, self.monotonic()
        try:
            row = self.builder(key, "layer", art)
            self.cloud.readonly(art["target"])
            art["snapshot"] = self.cloud.snapshot(art["target"])
            return {"wall_s": self.monotonic() - begin, "phases": row["phases"]}
        except Exception as error:
            failed = f"{type(error).__name__}: {error}"[:300]
            raise
        finally:
            self.tidy(key, art, failed)

    def perform(self, number, op, cond):
        key, samples, stop = f"c{number}-{op}", [], threading.Event()
        side = Watch(self.watch.probe, self.monotonic, self.sleep)

        def observe():
            while not stop.wait(WATCH_S):
                samples.append(side.look())

        watcher = threading.Thread(target=observe, daemon=True)
        begin = self.monotonic()
        self.rec("op_start", id=key, op=op, cond=cond, episode=self.watch.episode, clear_for_s=self.watch.clear_for())
        watcher.start()
        out, failed = {}, None
        try:
            if op.startswith("upload"):
                out = self.op_upload(key, *((2, False) if op == "upload-now" else (3, True)))
            elif op.startswith("deploy"):
                out = self.op_deploy(number, op.split("-")[1])
            else:
                out = self.op_build(key)
        except b4.Stop:
            raise
        except Exception as error:  # noqa: BLE001
            failed = f"{type(error).__name__}: {error}"[:400]
        finally:
            seconds = self.monotonic() - begin
            stop.set()
            watcher.join(timeout=90)
        self.rec("op_result", id=key, op=op, cond=cond, ok=failed is None, failed=failed, seconds=seconds, probes=len(samples),
                 stalled_probes=sum(s is True for s in samples), unknown_probes=sum(s is None for s in samples), **out)
        return failed

    def choose(self, done, reps, state):
        """Next cell for the current Ceph state. Calm work stays level with stall work so that stalls are not missed."""
        cond = "stall" if state else "calm"
        open_ = [op for op in OPS if done[op, cond] < reps]
        if not open_ or (cond == "calm" and self.watch.clear_for() < CALM_S):
            return None
        total = {c: sum(done[op, c] for op in OPS) for c in CONDS}
        if cond == "calm" and total["stall"] < reps * len(OPS) and total["calm"] > total["stall"]:
            return None
        return min(open_, key=lambda op: (done[op, cond], OPS.index(op))), cond

    def run_cells(self, reps, done, number, lock, paused):
        failures = 0
        while any(done[op, c] < reps for op in OPS for c in CONDS):
            if self.end - self.clock() < 3 * 3600:
                self.rec("window_end", done={f"{o}/{c}": done[o, c] for o in OPS for c in CONDS})
                return "window_end"
            state = self.watch.look()
            pick = None if state is None or paused() else self.choose(done, reps, state)
            held = lock() if pick else None
            if held is None:
                self.sleep(POLL_S)
                continue
            try:
                failures += bool(self.perform(number, *pick))
            finally:
                held()
            done[pick] += 1
            number += 1
            if failures >= MAX_FAILURES:
                raise b4.Stop(f"failure bound: {failures} failed operations")
        return "complete"


class Cloud(cold.Cloud):
    def upload_once(self, volume, key):
        store, image = self.c.block_storage, self.c.image
        self.bench.until(lambda: store.get_volume(volume), "available", 900)
        reply = store.upload_volume_to_image(volume, f"{self.marker}-{key}", disk_format="raw", container_format="bare",
                                             visibility="private")
        iid = str(uuid.UUID(reply["image_id"]))
        img = self.bench.until(lambda: image.get_image(iid), "active", UPLOAD_LIMIT_S)
        if img.owner != self.bench.PROJECT or img.disk_format != "raw" or img.size != b4.BOOT_GIB * 2**30:
            raise RuntimeError("uploaded image not proven")
        self.bench.until(lambda: store.get_volume(volume), "available", 900)
        return iid

    def drop_failed_image(self, key):
        """Glance normally removes a broken upload itself; anything left under this exact name is ours."""
        for img in list(self.c.image.images(name=f"{self.marker}-{key}", visibility="private")):
            self.delete_image(img.id, key)


def earlier(paths):
    done, number = Counter(), 0
    for path in paths:
        for line in (path / "ledger.jsonl").read_text().splitlines():
            row = json.loads(line)
            if row["event"] == "op_result":
                done[row["op"], row["cond"]] += 1
            if row["event"] == "op_start":
                number += 1
    return done, number


def main(argv):
    mode, out, reps, hours = argv[0], ROOT / argv[1], int(argv[2]), float(argv[3])
    done, number = earlier([ROOT / p for p in argv[4:]])
    if mode == "plan":
        print(json.dumps({"cells": len(OPS) * len(CONDS), "operations_left": len(OPS) * len(CONDS) * reps - sum(done.values())}))
        return 0
    os.umask(0o077)
    now = time.time()
    end = now + hours * 3600
    runpy.run_path(str(EXP / "b4-20261221b/run.py"), run_name="b4run")["c8_approval_overlap"](now, end)
    import hashlib

    import torch_pair as bench
    from palimpsest_local.benchmark_scenario_workloads import _python_argv

    art = small.prepared()
    if hashlib.sha256(bench.GUEST).hexdigest() != art["guest"].removeprefix("sha256:"):
        raise SystemExit("guest script differs from the one that prepared the artifacts")
    harness = Path(b4.__file__).read_text()
    wheel = (re.search(r'"(https://download-r2\.pytorch\.org/whl/cpu/torch-2\.8\.0[^"]+=)\{sha\}"', harness)[1]
             + re.search(r'sha = "([0-9a-f]{64})"', harness)[1])
    bench.CPU = FLAVOR
    marker = "bs-" + uuid.uuid4().hex[:12]
    keyword, attribute = re.search(r"(auth_\w+)=bench\.(\w+)", (ROOT / "small.py").read_text()).groups()
    cloud = Cloud(marker, **{keyword: getattr(bench, attribute)})

    def probe():
        status = bench.ceph("ceph", "--id", "cinder", "status", "-f", "json")
        return {"checks": list(status["health"]["checks"]), "pgs": [x["state_name"] for x in status["pgmap"]["pgs_by_state"]]}

    def lock():
        try:
            fd = small.lock()
        except BlockingIOError:
            return None
        return lambda: os.close(fd)

    out.mkdir(mode=0o700)
    source = cloud.volume("source", b4.BOOT_GIB, image=art["image"])  # our own clone; the prepared volume stays untouched
    orch = Cond(cloud, out / "ledger.jsonl", end=end, marker=marker, out=out, base_image=bench.BASE, wheel=wheel,
                argv=_python_argv("torch-cpu", {"timeout_seconds": 300, "matrix_size": 1024, "iterations": 10}),
                guest=(ROOT / "cold_guest.py").read_text(), deploy_guest=bench.GUEST.decode(), prepared=art, source=source,
                watch=Watch(probe, time.monotonic, time.sleep))
    orch.rec("begin", reps=reps, ops=OPS, vms=VMS, calm_s=CALM_S, clear_s=CLEAR_S, earlier=argv[4:])
    status = "failed"
    try:
        status = orch.run_cells(reps, done, number, lock, (ROOT / "PAUSE").exists)
        orch.keep.discard(source)
        cloud.delete_volume(source)
    except BaseException as error:
        orch.rec("stopped", error=f"{type(error).__name__}: {error}"[:600])
        for server in cloud.list_owned()[0]:
            cloud.delete_server(server)
        raise
    finally:
        (out / "state.json").write_text(json.dumps({"status": status, "marker": marker, "finished": time.time(), "retained": sorted(orch.keep)}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
