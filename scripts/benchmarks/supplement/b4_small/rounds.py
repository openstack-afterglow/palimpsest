"""Many-round B4 small variant: is the same golden image / same built layer deployable to N VMs at once, up to the verified computation?

A failed VM is an outcome (console saved, VM deleted, its volumes retained), not a reason to stop. No host constraint.
Layer path = per-VM copy-on-write clone of ONE snapshot of ONE built layer store (the product's #190 design), not a multi-attached volume.
Usage: rounds.py plan|run OUT SIZES ROUNDS HOURS [START_ROUND [START_PAIR]]
"""
import json, os, random, runpy, statistics, sys, threading, time, uuid
from concurrent.futures import ThreadPoolExecutor

import small
from small import EXP, FLAVOR, RAM_MIB, ROOT, b4

AUTH_TRIES, AUTH_WAIT_S = 10, 20
OBSERVE_TRIES, RELEASE_TRIES, RETRY_S, MAX_DEFERRED = 3, 4, 30, 20
MAX_FAILED_VMS, MAX_DEAD_BATCHES, ADMIT_TRIES, ADMIT_WAIT_S = 40, 3, 12, 300


def round_batches(rnd, sizes):
    out = []
    order = list(sizes)
    random.Random(f"{b4.SEED}:rounds:{rnd}").shuffle(order)  # same size order for both paths in a round
    for i, c in enumerate(order):
        paths = b4.PATHS if (rnd + i) % 2 == 0 else b4.PATHS[::-1]  # adjacent pair, order alternates
        out += [{"round": rnd, "path": p, "c": c, "state": "pair"} for p in paths]
    return out


class Rounds(b4.Orchestrator):
    def __init__(self, *a, out, **k):
        super().__init__(*a, **k)
        self.out, self.failed_vms, self.dead, self.deferred = out, 0, 0, 0

    def admit(self, c):
        for n in range(ADMIT_TRIES):
            try:
                return self.cloud.preflight(c * b4.CORES_PER_VM, 2 * c)
            except Exception as error:  # quota taken by other users, API timeout, health probe
                self.rec("admission_wait", attempt=n + 1, error=f"{type(error).__name__}: {error}"[:300])
                self.sleep(ADMIT_WAIT_S)
        raise b4.Stop("admission refused for an hour")

    def parent_of(self, volume):
        """Clone lineage is a side observation made after the measurement; losing it must not stop the campaign (rounds10b did)."""
        for n in range(OBSERVE_TRIES):
            try:
                return self.cloud.parent(volume)
            except Exception as error:
                reason = f"{type(error).__name__}: {error}"[:200]
                self.sleep(RETRY_S)
        return {"unverified": reason}

    def release(self, rows):
        """Delete a finished batch. Slow or unreachable APIs are retried, then left to the final cleanup and counted."""
        def gone(error):
            return "NotFound" in type(error).__name__

        def drop(row):
            steps = [(self.cloud.delete_server, row["server"])] + [(self.cloud.delete_volume, v) for v in row["volumes"]]
            for step, ident in steps:
                for n in range(RELEASE_TRIES):
                    try:
                        step(ident)
                        break
                    except b4.Stop:
                        raise  # ownership mismatch
                    except Exception as error:
                        if gone(error):
                            break
                        if n == RELEASE_TRIES - 1:
                            self.rec("release_deferred", key=row["key"], id=ident, error=f"{type(error).__name__}: {error}"[:300])
                            return 1
                        self.sleep(RETRY_S)
            self.rec("released", key=row["key"], server=row["server"], volumes=row["volumes"])
            return 0

        with ThreadPoolExecutor(len(rows)) as pool:
            self.deferred += sum(pool.map(drop, rows))
        if self.deferred >= MAX_DEFERRED:
            raise b4.Stop(f"{self.deferred} releases deferred")

    def discard_failed(self, key):
        """Delete only this key's VM; keep its volumes."""
        for sid in self.cloud.servers_named(key):
            try:
                (self.out / f"console-{key}.txt").write_text(self.cloud.console(sid) or "")
            except Exception as error:
                self.rec("console_unavailable", key=key, error=str(error)[:200])
            self.cloud.delete_server(sid)
        vols = self.cloud.volumes_named(key)
        self.keep.update(vols)
        self.rec("vm_discarded", key=key, retained_volumes=vols)

    def one(self, spec):
        c, path = spec["c"], spec["path"]
        bid = f"r{spec['round']}-{path[0]}{c}"
        check = self.admit(c)
        self.rec("batch_start", id=bid, **spec, preflight=check)
        barrier, begun = threading.Barrier(c), self.monotonic()

        def work(i):
            try:
                barrier.wait(timeout=180)
                return self.deploy(bid, path, i)
            except Exception as error:
                self.rec("vm_failed", key=f"{bid}-{i}", batch=bid, error=f"{type(error).__name__}: {error}"[:400])
                return f"{bid}-{i}"

        with ThreadPoolExecutor(c) as pool:
            rows = list(pool.map(work, range(c)))
        done, bad = [r for r in rows if isinstance(r, dict)], [r for r in rows if isinstance(r, str)]
        ended = max((r["end"] for r in done), default=None)
        for row in done:
            for volume in row["volumes"]:
                self.rec("clone", key=row["key"], volume=volume, parent=self.parent_of(volume))
        self.rec("batch_result", id=bid, **spec, ok=len(done), failed=len(bad), wall_s=None if bad else ended - begun,
                 per_vm_s=sorted(r["total_s"] for r in done))
        for key in bad:
            self.discard_failed(key)
        if done:
            self.release(done)
        self.failed_vms += len(bad)
        self.dead = 0 if done else self.dead + 1
        if self.failed_vms >= MAX_FAILED_VMS or self.dead >= MAX_DEAD_BATCHES:
            raise b4.Stop(f"failure bound: {self.failed_vms} failed VMs, {self.dead} dead batches in a row")

    def run_rounds(self, sizes, rounds, start=0, pair=0):
        spent = []
        for rnd in range(start, rounds):
            t = self.monotonic()
            if self.end - self.clock() < 1.3 * max(spent, default=4500) + 2700:
                self.rec("window_end", completed_rounds=rnd)
                return
            for spec in round_batches(rnd, sizes)[2 * pair if rnd == start else 0:]:
                self.one(spec)
            spent.append(self.monotonic() - t)
            self.rec("round_done", round=rnd, seconds=spent[-1])


class Cloud(small.SmallCloud):
    @property
    def c(self):
        """Authentication changes nothing, so a public-endpoint timeout is retried (it stopped rounds10 at 31/100 batches)."""
        for n in range(AUTH_TRIES):
            try:
                return super().c
            except Exception as error:
                if n == AUTH_TRIES - 1 or not any(t in str(error) for t in ("timed out", "Could not find versioned identity", "Unable to establish")):
                    raise
                time.sleep(AUTH_WAIT_S)

    def _named(self, rows, key, suffixes):
        names = {f"{self.marker}-{key}{s}" for s in suffixes}
        return [r.id for r in rows if r.name in names and r.project_id == self.bench.PROJECT
                and (r.metadata or {}).get("palimpsest_proof") == self.marker]

    def servers_named(self, key):
        return self._named(self.c.compute.servers(details=True), key, ("",))

    def volumes_named(self, key):
        return self._named(self.c.block_storage.volumes(details=True), key, ("-boot", "-store"))


def main(argv):
    mode, out, sizes, rounds, hours = argv[0], ROOT / argv[1], [int(x) for x in argv[2].split(",")], int(argv[3]), float(argv[4])
    if max(sizes) > b4.HARD_VM_LIMIT:
        raise SystemExit("above the approved simultaneous-VM limit")
    start = int(argv[5]) if len(argv) > 5 else 0  # continue an interrupted campaign with the same per-round order
    pair = int(argv[6]) if len(argv) > 6 else 0  # pairs of the first round that are already complete
    now = time.time(); end = now + hours * 3600
    overlap = runpy.run_path(str(EXP / "b4-20261221b/run.py"), run_name="b4run")["c8_approval_overlap"]
    overlap(now, end)
    if mode == "plan":
        b = [x for r in range(start, rounds) for x in round_batches(r, sizes)[2 * pair if r == start else 0:]]
        print(json.dumps({"batches": len(b), "vms": sum(x["c"] for x in b), "peak": max(x["c"] for x in b), "round0": b[:10], "c8_overlap": False}))
        return 0
    os.umask(0o077)
    fd = small.lock()
    import hashlib
    import torch_pair as bench
    from palimpsest_local.benchmark_scenario_workloads import _python_argv
    art = small.prepared()
    if hashlib.sha256(bench.GUEST).hexdigest() != art["guest"].removeprefix("sha256:"):
        raise SystemExit("guest script differs from the one that prepared the artifacts")
    bench.CPU = FLAVOR
    warnings = next(v for k, v in vars(bench).items() if k in small_auth_name())
    marker = "bs-" + uuid.uuid4().hex[:12]
    cloud = Cloud(marker, auth_warnings=warnings)
    c = cloud.c
    image, snap, store = c.image.get_image(art["image"]), c.block_storage.get_snapshot(art["snapshot"]), c.block_storage.get_volume(art["store"])
    fl = c.compute.get_flavor(FLAVOR)
    if (image.status, image.size, snap.status, snap.volume_id, str(store.metadata.get("readonly")).lower(), fl.vcpus, fl.ram) != (
            "active", 20 * 2**30, "available", art["store"], "true", 1, RAM_MIB):
        raise SystemExit("prepared artifacts or flavor changed")
    out.mkdir(mode=0o700)
    orch = Rounds(cloud, out / "ledger.jsonl", end=end, marker=marker, build=art["build"], template_store=art["store"], out=out,
                  argv=_python_argv("torch-cpu", {"timeout_seconds": 300, "matrix_size": 1024, "iterations": 10}),
                  golden_image=art["image"], base_image=bench.BASE, guest=bench.GUEST.decode(), store_snapshot=art["snapshot"])
    orch.rec("begin", flavor=fl.name, sizes=sizes, rounds=rounds, start_round=start, start_pair=pair, artifacts_from="b4-20261218")
    status = "failed"
    try:
        orch.run_rounds(sizes, rounds, start, pair)
        orch.cleanup()
        status = "complete"
    except BaseException as error:
        orch.rec("stopped", error=f"{type(error).__name__}: {error}"[:600])
        for server in cloud.list_owned()[0]:
            cloud.delete_server(server)
        orch.rec("retained_after_failure", volumes=cloud.list_owned()[1])
        raise
    finally:
        (out / "state.json").write_text(json.dumps({"status": status, "marker": marker, "finished": time.time(), "retained": sorted(orch.keep)}))
        os.close(fd)
    return 0


def small_auth_name():
    """Attribute name that small.py passes as auth_warnings (read from its source, not retyped)."""
    import re
    return re.findall(r"auth_warnings=bench\.(\w+)", (ROOT / "small.py").read_text())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
