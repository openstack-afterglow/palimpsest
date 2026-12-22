"""Reuse and change cost: K model variants that share one CPU PyTorch environment.

Stages: initial (all K variants), change_model (one variant's weights), change_common (NumPy version, affects all K).
Arms: layer         one shared environment layer + one small layer per variant
      golden-fresh  every image is built from the plain OS image
      golden-patch  best case for images: clone an existing golden snapshot and replace only what changed
All arms publish by Cinder snapshot, so the Glance upload (about 25 min per 20 GiB image in cold.py) is NOT in any arm.
Every new artifact is booted and must return the exact checksum of its own weights and the expected NumPy version.
Bytes are allocated RBD bytes per artifact (rbd du), read after the builder VM is gone.
Usage: reuse.py plan|run OUT REPS HOURS
"""
import base64
import binascii
import json
import os
import re
import runpy
import sys
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import cold
import small
from small import EXP, FLAVOR, ROOT, b4

ARMS = ("layer", "golden-fresh", "golden-patch")
VARIANTS, MODEL_MIB, BASE_GIB, VARIANT_GIB, IMAGE_GIB = 4, 200, 12, 2, b4.BOOT_GIB
NUMPY = ("numpy==2.2.6", "numpy==2.2.5")
MAX_LEAKS, MAX_FAILED = 8, 4
cold.PACKAGES.update({"build-base": ["python3-venv", "squashfs-tools"], "build-variant": ["squashfs-tools"],
                      "build-golden": ["python3-venv", "cloud-guest-utils"], "patch-common": ["python3-venv"]})


def seed(rep, variant, version):
    return f"palimpsest-reuse:{rep}:{variant}:{version}"


def stages(arm):
    """[(stage, [(artifact, action, parent artifact, variant, model version, numpy index)], [variants to deploy])]"""
    every = range(VARIANTS)
    if arm == "layer":
        return [("initial", [("base-0", "build-base", None, None, 0, 0)]
                 + [(f"v{i}-0", "build-variant", None, i, 0, 0) for i in every], list(every)),
                ("change_model", [("v0-1", "build-variant", None, 0, 1, 0)], [0]),
                ("change_common", [("base-1", "build-base", None, None, 0, 1)], list(every))]
    if arm == "golden-fresh":
        return [("initial", [(f"v{i}-0", "build-golden", None, i, 0, 0) for i in every], list(every)),
                ("change_model", [("v0-1", "build-golden", None, 0, 1, 0)], [0]),
                ("change_common", [(f"v{i}-2", "build-golden", None, i, int(i == 0), 1) for i in every], list(every))]
    return [("initial", [("v0-0", "build-golden", None, 0, 0, 0)]
             + [(f"v{i}-0", "patch-model", "v0-0", i, 0, 0) for i in every if i], list(every)),
            ("change_model", [("v0-1", "patch-model", "v0-0", 0, 1, 0)], [0]),
            ("change_common", [(f"v{i}-2", "patch-common", "v0-1" if i == 0 else f"v{i}-0", i, int(i == 0), 1) for i in every],
             list(every))]


class Reuse(cold.Cold):
    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.leaks = 0

    def result(self, server, cfg, seconds):
        limit = self.monotonic() + self.deadline(seconds)
        while self.monotonic() < limit:
            row = None
            for match in b4.SENTINEL.finditer(self.cloud.console(server)):
                try:
                    row = json.loads(zlib.decompress(base64.b64decode(match[1], validate=True)))
                    break
                except (binascii.Error, zlib.error, ValueError):
                    continue  # damaged or half-printed copy
            if row:
                if row["nonce"] != cfg["nonce"] or row["arm"] != cfg["arm"]:
                    raise RuntimeError("nonce mismatch")
                if not row["ok"]:
                    raise RuntimeError(f"guest failed: {row['error']} {row.get('tool', '')} {row.get('detail', '')}"[:380])
                return row
            self.sleep(3)
        raise TimeoutError("no guest result: " + cfg["arm"])

    def attempt(self, what, call, *args):
        """Cleanup must not void a finished measurement: record a leak and go on, up to a bound."""
        try:
            call(*args)
        except Exception as error:
            self.leaks += 1
            self.rec("leaked", what=what, id=args[0], error=f"{type(error).__name__}: {error}"[:300])
            if self.leaks >= MAX_LEAKS:
                raise b4.Stop(f"{self.leaks} resources could not be deleted") from error

    def make(self, key, rep, spec, made):
        name, action, parent, variant, version, numpy = spec
        t0, golden = self.monotonic(), "golden" in key
        gib = IMAGE_GIB if golden else BASE_GIB if variant is None else VARIANT_GIB
        boot = self.cloud.volume(f"{key}-{name}-build", cold.BUILD_GIB, image=self.base_image)
        origin = {"snapshot": made[parent]["snapshot"]} if parent else {"image": self.base_image} if golden else {}
        art = made[name] = {"volume": self.cloud.volume(f"{key}-{name}-art", gib, **origin), "gib": gib}
        cfg = {"arm": action, "nonce": uuid.uuid4().hex, "target": art["volume"], "target_gib": gib, "wheel": self.wheel,
               "numpy": NUMPY[numpy], "model_seed": seed(rep, variant, version), "model_mib": MODEL_MIB}
        with self.cloud.build_flavor():
            server, _, _ = self.cloud.server(f"{key}-{name}-build", self.data(cfg), [boot], begin=self.monotonic())
        limit = self.monotonic() + self.deadline(900)
        while "B1ATTACH " + cfg["nonce"] not in self.cloud.console(server):
            if self.monotonic() > limit:
                raise TimeoutError("builder did not request its volume")
            self.sleep(3)
        self.cloud.attach(server, art["volume"])
        row = self.result(server, cfg, 3600)
        self.cloud.delete_server(server)
        self.cloud.settled(art["volume"])
        art["snapshot"] = self.cloud.snapshot(art["volume"])
        art.update({k: row[k] for k in ("blob", "blob_bytes", "expect") if k in row})
        if "expect" not in art and parent:
            art["expect"] = made[parent]["expect"]
        seconds = self.monotonic() - t0
        self.attempt("builder-boot", self.cloud.delete_volume, boot)
        return {"artifact": name, "action": action, "seconds": seconds, "phases": row["phases"], "blob_bytes": row.get("blob_bytes")}

    def verify(self, key, stage, variant, live, numpy):
        started, name, art = self.monotonic(), f"{key}-{stage}-run{variant}", live[variant]
        cfg = {"arm": "run-layer" if "base" in live else "run-golden", "nonce": uuid.uuid4().hex}
        if "base" in live:
            volumes = [self.cloud.volume(f"{name}-boot", IMAGE_GIB, image=self.base_image)]
            for part, source in (("base", live["base"]), ("variant", art)):
                store = self.cloud.volume(f"{name}-{part}", source["gib"], snapshot=source["snapshot"])
                self.cloud.readonly(store)
                volumes.append(store)
                cfg[part] = {"store": store, "gib": source["gib"], "blob": source["blob"], "blob_bytes": source["blob_bytes"]}
        else:
            volumes = [self.cloud.volume(f"{name}-boot", IMAGE_GIB, snapshot=art["snapshot"])]
        server, _, active = self.cloud.server(name, self.data(cfg), volumes, begin=started)
        row = self.result(server, cfg, 1500)
        want = {"torch": "2.8.0+cpu", "numpy": NUMPY[numpy].split("==")[1], **art["expect"]}
        if row["proof"] != want:
            raise RuntimeError(f"wrong computation: {row['proof']} != {want}"[:380])
        end = self.monotonic()
        self.rec("verified", id=key, stage=stage, variant=variant, active_s=active, total_s=end - started, phases=row["phases"])
        return end

    def arm(self, rep, arm):
        key, made, live, failed = f"u{rep}-{arm}", {}, {}, None
        self.rec("arm_start", id=key, rep=rep, arm=arm)
        try:
            for stage, builds, deploy in stages(arm):
                self.admit_cold()
                t0, rows = self.monotonic(), []
                for spec in builds:
                    rows.append(self.make(key, rep, spec, made))
                    live["base" if spec[3] is None else spec[3]] = made[spec[0]]
                ready = self.monotonic() - t0
                numpy = builds[-1][5]
                with ThreadPoolExecutor(len(deploy)) as pool:
                    ends = list(pool.map(lambda v, s=stage, n=numpy: self.verify(key, s, v, live, n), deploy))
                done = max(ends) - t0
                for sid in self.cloud.owned_servers(f"{key}-{stage}"):
                    self.attempt("consumer", self.cloud.delete_server, sid)
                for vid in self.cloud.owned_volumes(f"{key}-{stage}"):
                    self.attempt("consumer-volume", self.cloud.delete_volume, vid)
                for row in rows:
                    row["allocated_bytes"] = self.cloud.allocated(made[row["artifact"]]["volume"])
                self.rec("stage_result", id=key, rep=rep, arm=arm, stage=stage, ready_s=ready, verified_s=done,
                         vms=len(deploy), builds=rows, live=sorted({n for n, a in made.items() if a in live.values()}))
        except b4.Stop:
            raise
        except Exception as error:
            failed = f"{type(error).__name__}: {error}"[:500]
        self.rec("arm_result", id=key, rep=rep, arm=arm, failed=failed)
        for sid in self.cloud.owned_servers(key):
            if failed:
                try:
                    (self.out / f"console-{key}-{sid[:8]}.txt").write_text(self.cloud.console(sid) or "")
                except Exception as error:
                    self.rec("console_unavailable", id=key, error=str(error)[:200])
            self.attempt("server", self.cloud.delete_server, sid)
        if failed:  # keep volumes and snapshots for diagnosis
            self.rec("retained", id=key, volumes=self.cloud.owned_volumes(key), snapshots=[a.get("snapshot") for a in made.values()])
            return failed
        for name in reversed(made):  # clones before the snapshot they came from
            self.attempt("snapshot", self.cloud.delete_snapshot, made[name]["snapshot"])
            self.attempt("artifact", self.cloud.delete_volume, made[name]["volume"])
        self.rec("arm_clean", id=key, servers=self.cloud.owned_servers(key), volumes=self.cloud.owned_volumes(key))
        return None

    def run_reuse(self, reps):
        failures, slowest = 0, 0
        for rep in range(reps):
            begin = self.monotonic()
            if self.end - self.clock() < 1.3 * (slowest or 5400) + 1800:
                self.rec("window_end", completed_reps=rep)
                return "window_end"
            for arm in ARMS[rep % 3:] + ARMS[:rep % 3]:
                failures += bool(self.arm(rep, arm))
                if failures >= MAX_FAILED:
                    raise b4.Stop(f"failure bound: {failures} failed arms")
            slowest = max(slowest, self.monotonic() - begin)
        return "complete"


class Cloud(cold.Cloud):
    def settled(self, vid):
        self.bench.until(lambda: self.c.block_storage.get_volume(vid), "available", 900)

    def allocated(self, vid):
        """Allocated bytes of the volume and its snapshots, without the parent it was cloned from. Read-only."""
        rows = self.bench.ceph("rbd", "--id", "cinder", "du", "volumes/volume-" + vid, "--format", "json")["images"]
        return sum(int(r["used_size"]) for r in rows)


def main(argv):
    mode, out, reps, hours = argv[0], ROOT / argv[1], int(argv[2]), float(argv[3])
    if mode == "plan":
        print(json.dumps({a: {s: [b[0] for b in builds] for s, builds, _ in stages(a)} for a in ARMS}, indent=1))
        return 0
    now = time.time()
    end = now + hours * 3600
    runpy.run_path(str(EXP / "b4-20261221b/run.py"), run_name="b4run")["c8_approval_overlap"](now, end)
    harness = Path(b4.__file__).read_text()
    wheel = (re.search(r'"(https://download-r2\.pytorch\.org/whl/cpu/torch-2\.8\.0[^"]+=)\{sha\}"', harness)[1]
             + re.search(r'sha = "([0-9a-f]{64})"', harness)[1])
    os.umask(0o077)
    fd = small.lock()
    import torch_pair as bench

    bench.CPU = FLAVOR
    marker = "bs-" + uuid.uuid4().hex[:12]
    keyword, attribute = re.search(r"(auth_\w+)=bench\.(\w+)", (ROOT / "small.py").read_text()).groups()
    cloud = Cloud(marker, **{keyword: getattr(bench, attribute)})
    out.mkdir(mode=0o700)
    orch = Reuse(cloud, out / "ledger.jsonl", end=end, marker=marker, out=out, base_image=bench.BASE, argv=[],
                 guest=(ROOT / "reuse_guest.py").read_text(), wheel=wheel, ref=None, consumers=VARIANTS)
    orch.rec("begin", reps=reps, arms=ARMS, variants=VARIANTS, model_mib=MODEL_MIB, numpy=NUMPY, consumer_flavor=FLAVOR,
             builder_flavor=cold.BUILD_FLAVOR)
    status = "failed"
    try:
        status = orch.run_reuse(reps)
    except BaseException as error:
        orch.rec("stopped", error=f"{type(error).__name__}: {error}"[:600])
        for server in cloud.list_owned()[0]:
            cloud.delete_server(server)
        raise
    finally:
        (out / "state.json").write_text(json.dumps({"status": status, "marker": marker, "finished": time.time()}))
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
