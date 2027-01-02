"""Many-round concurrent deployment of one prepared golden image and one prepared layer, up to the computation.

A failed VM is an outcome (console saved, VM deleted, its volumes kept), not a reason to stop. Every layer VM gets its
own copy-on-write clone of one snapshot of one layer volume, never the shared volume itself.
"""

import random

from .campaign import BOOT_GIB, STORE_GIB, brief
from .cloud import Stop, WindowEnd
from .cold import Cold

SEED, PATHS = 20261217, ("golden", "layer")
OBSERVE_TRIES, RELEASE_TRIES, RETRY_S, MAX_DEFERRED = 3, 4, 30, 20
MAX_FAILED_VMS, MAX_DEAD_BATCHES = 40, 3


def round_batches(rnd, sizes):
    order, out = list(sizes), []
    random.Random(f"{SEED}:rounds:{rnd}").shuffle(order)  # same size order for both paths in a round
    for i, c in enumerate(order):
        paths = PATHS if (rnd + i) % 2 == 0 else PATHS[::-1]  # adjacent pair, order alternates
        out += [{"round": rnd, "path": p, "c": c} for p in paths]
    return out


def plan(rounds, sizes, start=0, pair=0):
    """`pair` skips the pairs of the first round that an interrupted campaign already completed."""
    return [b for r in range(start, rounds) for b in round_batches(r, sizes)[2 * pair if r == start else 0 :]]


class Rounds(Cold):
    def __init__(self, *a, prepared, **k):
        super().__init__(*a, consumers=0, **k)
        self.art, self.keep, self.failed_vms, self.dead, self.deferred = prepared, set(), 0, 0, 0

    def lineage(self, volume):
        """A side observation made after the measurement; losing it must not stop the campaign."""
        reason = "interrupted"
        for _ in range(OBSERVE_TRIES):
            if self.cloud.stopping:
                break
            try:
                return self.cloud.parent(volume)
            except Exception as error:
                reason = brief(error, 200)
                self.pause(RETRY_S)
        return {"unverified": reason}

    def release(self, rows):
        """Delete a finished batch. Slow volume deletes are retried, then left to the final cleanup and counted."""

        def drop(row):
            steps = [(self.cloud.delete_server, row["server"])]
            steps += [(self.cloud.delete_volume, v) for v in row["volumes"]]
            for step, ident in steps:
                for n in range(RELEASE_TRIES):
                    try:
                        step(ident)
                        break
                    except Stop:
                        raise  # ownership mismatch
                    except Exception as error:
                        if "NotFound" in type(error).__name__:
                            break
                        if n == RELEASE_TRIES - 1 and ident == row["server"]:
                            raise Stop(f"VM could not be deleted: {ident}") from error
                        if n == RELEASE_TRIES - 1:
                            self.rec("release_deferred", key=row["key"], id=ident, error=brief(error, 300))
                            return 1
                        self.sleep(RETRY_S)
            self.rec("released", key=row["key"], server=row["server"], volumes=row["volumes"])
            return 0

        self.deferred += sum(self.parallel(drop, rows))
        if self.deferred >= MAX_DEFERRED:
            raise Stop(f"{self.deferred} releases deferred")

    def discard(self, key):
        self.save_consoles(key)
        self.clear(key)
        volumes = self.cloud.owned_volumes(key)
        self.keep.update(volumes)
        self.rec("vm_discarded", key=key, retained_volumes=volumes)

    def one(self, spec):
        c, path = spec["c"], spec["path"]
        bid = f"r{spec['round']}-{path[0]}{c}"
        gib = c * (BOOT_GIB + (STORE_GIB if path == "layer" else 0))
        check = self.admit(builders=0, consumers=c, volumes=2 * c, gib=gib, snapshots=0)
        self.rec("batch_start", id=bid, **spec, preflight=check)
        begun = self.monotonic()
        done, bad = self.deploy(bid, path, self.art, c)
        wall = None if bad else max(r["end"] for r in done) - begun
        parent = {}
        for row in done:
            for volume in row["volumes"]:
                if "unverified" not in parent:  # Ceph out of reach: do not keep the VMs of this batch waiting
                    parent = self.lineage(volume) or {}
                self.rec("clone", key=row["key"], volume=volume, parent=parent)
        self.rec("batch_result", id=bid, **spec, ok=len(done), failed=len(bad), wall_s=wall,
                 per_vm_s=sorted(r["total_s"] for r in done))  # fmt: skip
        for key in bad:
            self.discard(key)
        if done:
            self.release(done)
        self.failed_vms += len(bad)
        self.dead = 0 if done else self.dead + 1
        if self.failed_vms >= MAX_FAILED_VMS or self.dead >= MAX_DEAD_BATCHES:
            raise Stop(f"failure bound: {self.failed_vms} failed VMs, {self.dead} dead batches in a row")

    def run(self, specs):
        """Start a round only when it can finish inside the window; a half round cannot be compared."""
        slowest, status = 0, "complete"
        for rnd in sorted({s["round"] for s in specs}):
            begin = self.monotonic()
            if self.end - self.clock() < 1.3 * (slowest or 4500) + 2700:
                self.rec("window_end", next_round=rnd)
                status = "window_end"
                break
            try:
                for spec in (s for s in specs if s["round"] == rnd):
                    self.one(spec)
            except WindowEnd:  # the wait for quota used up the time; the ledger shows the finished pairs
                self.rec("window_end", **spec)
                status = "window_end"
                break
            slowest = max(slowest, self.monotonic() - begin)
            self.rec("round_done", round=rnd, seconds=self.monotonic() - begin)
        self.cleanup()
        return status

    def cleanup(self):
        self.clear()
        volumes = set(self.cloud.owned_volumes()) - self.keep
        for vid in sorted(volumes):
            self.cloud.delete_volume(vid)
        self.rec("clean", volumes=sorted(volumes), retained=sorted(self.keep))
