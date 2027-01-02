"""Reuse and change cost: four model variants that share one CPU PyTorch environment.

Stages: initial (all variants), change_model (one variant's weights), change_common (NumPy version, affects all).
layer         one shared environment layer + one small layer per variant
golden-fresh  every image is built from the plain OS image
golden-patch  best case for images: clone an existing golden snapshot and replace only what changed

All arms publish by Cinder snapshot, so no arm contains a Glance upload. Builds run one at a time or, with `--jobs 4`,
up to four together; a build that clones an artifact of the same stage waits for it. Every new artifact is booted and must return the exact checksum of its own weights and the expected NumPy version.
"""

import threading
import uuid

from .campaign import BOOT_GIB, BUILD_GIB, WHEEL, Campaign, brief
from .cloud import Stop, WindowEnd
from .cold import order

ARMS = ("layer", "golden-fresh", "golden-patch")
VARIANTS, MODEL_MIB, BASE_GIB, VARIANT_GIB = 4, 200, 12, 2
NUMPY = ("numpy==2.2.6", "numpy==2.2.5")
MAX_LEAKS, MAX_FAILED = 8, 4


def seed(rep, variant, version):
    return f"palimpsest-reuse:{rep}:{variant}:{version}"


def stages(arm):
    """[(stage, [(artifact, action, parent artifact, variant, model version, numpy index)], [variants to deploy])]"""
    every = list(range(VARIANTS))
    if arm == "layer":
        base = [("base-0", "build-base", None, None, 0, 0)]
        return [
            ("initial", base + [(f"v{i}-0", "build-variant", None, i, 0, 0) for i in every], every),
            ("change_model", [("v0-1", "build-variant", None, 0, 1, 0)], [0]),
            ("change_common", [("base-1", "build-base", None, None, 0, 1)], every),
        ]
    if arm == "golden-fresh":
        return [
            ("initial", [(f"v{i}-0", "build-golden", None, i, 0, 0) for i in every], every),
            ("change_model", [("v0-1", "build-golden", None, 0, 1, 0)], [0]),
            ("change_common", [(f"v{i}-2", "build-golden", None, i, int(i == 0), 1) for i in every], every),
        ]
    first = [("v0-0", "build-golden", None, 0, 0, 0)]
    newest = ["v0-1", *(f"v{i}-0" for i in every[1:])]
    return [
        ("initial", first + [(f"v{i}-0", "patch-model", "v0-0", i, 0, 0) for i in every[1:]], every),
        ("change_model", [("v0-1", "patch-model", "v0-0", 0, 1, 0)], [0]),
        ("change_common", [(f"v{i}-2", "patch-common", newest[i], i, int(i == 0), 1) for i in every], every),
    ]


def plan(reps, start=0, arms=ARMS, jobs=(1,)):
    if tuple(arms) == ARMS and tuple(jobs) == (1,):  # the order of the December 2026 campaign
        return [{"rep": r, "arm": a, "jobs": 1} for r in range(start, reps) for a in ARMS[r % 3 :] + ARMS[: r % 3]]
    cells = [(a, j) for j in jobs for a in arms]
    return [{"rep": r, "arm": a, "jobs": j} for r in range(start, reps) for a, j in order(r, cells)]


def unit(rep, arm, jobs):
    """Name prefix of one measured cell; no prefix may be another one plus "-"."""
    return f"u{rep}-{arm}" if jobs == 1 else f"u{rep}j{jobs}-{arm}"


def waves(builds):
    """Builds that may run together: those that clone an artifact of this stage come after it."""
    new = {spec[0] for spec in builds}
    first = [spec for spec in builds if spec[2] not in new]
    return [wave for wave in (first, [spec for spec in builds if spec[2] in new]) if wave]


def size(arm, variant):
    return BOOT_GIB if arm != "layer" else BASE_GIB if variant is None else VARIANT_GIB


class Reuse(Campaign):
    PACKAGES = {
        "build-base": ["python3-venv", "squashfs-tools"],
        "build-variant": ["squashfs-tools"],
        "build-golden": ["python3-venv", "cloud-guest-utils"],
        "patch-common": ["python3-venv"],
    }

    def __init__(self, *a, **k):
        super().__init__(*a, **k)
        self.leaks = 0

    def attempt(self, what, call, *args):
        """Cleanup must not void a finished measurement: record a leak and go on, up to a bound."""
        try:
            call(*args)
        except Exception as error:
            self.leaks += 1
            self.rec("leaked", what=what, id=args[0], error=brief(error, 300))
            if self.leaks >= MAX_LEAKS:
                raise Stop(f"{self.leaks} resources could not be deleted") from error

    def make(self, key, rep, arm, spec, made):
        name, action, parent, variant, version, numpy = spec
        t0, gib = self.monotonic(), size(arm, variant)
        boot = self.create("volume", f"{key}-{name}-build", BUILD_GIB, image=self.base_image)
        origin = {}
        if parent:
            origin = {"snapshot": made[parent]["snapshot"]}
        elif arm != "layer":
            origin = {"image": self.base_image}
        art = made[name] = {"volume": self.create("volume", f"{key}-{name}-art", gib, **origin), "gib": gib}
        cfg = {"arm": action, "target_gib": gib, "wheel": WHEEL, "numpy": NUMPY[numpy],
               "model_seed": seed(rep, variant, version), "model_mib": MODEL_MIB}  # fmt: skip
        row = self.build(f"{key}-{name}-build", cfg, boot, art["volume"], 3600)
        self.cloud.settled(art["volume"])
        art["snapshot"] = self.create("snapshot", art["volume"])
        art.update({k: row[k] for k in ("blob", "blob_bytes", "expect") if k in row})
        if "expect" not in art and parent:
            art["expect"] = made[parent]["expect"]
        return {"artifact": name, "action": action, "seconds": self.monotonic() - t0, "phases": row["phases"],
                "blob_bytes": row.get("blob_bytes"), "boot": boot}  # fmt: skip

    def build_all(self, key, rep, arm, builds, made, jobs):
        """Up to `jobs` builds at a time. After a failure the running builds end and no further one starts."""
        broken, rows = threading.Event(), {}

        def work(spec):
            if broken.is_set():
                return
            try:
                rows[spec[0]] = self.make(key, rep, arm, spec, made)
            except BaseException:
                broken.set()
                raise

        for wave in waves(builds):
            if jobs == 1:
                for spec in wave:
                    work(spec)
            else:
                self.parallel(work, wave, jobs)
        return [rows[spec[0]] for spec in builds]

    def verify(self, key, stage, variant, live, numpy):
        started, name, art = self.monotonic(), f"{key}-{stage}-run{variant}", live[variant]
        cfg = {"arm": "run-layer" if "base" in live else "run-golden", "nonce": uuid.uuid4().hex}
        if "base" in live:
            volumes = [self.create("volume", f"{name}-boot", BOOT_GIB, image=self.base_image)]
            for part, source in (("base", live["base"]), ("variant", art)):
                store = self.create("volume", f"{name}-{part}", source["gib"], snapshot=source["snapshot"])
                self.cloud.readonly(store)
                volumes.append(store)
                cfg[part] = {"store": store, **{k: source[k] for k in ("gib", "blob", "blob_bytes")}}
        else:
            volumes = [self.create("volume", f"{name}-boot", BOOT_GIB, snapshot=art["snapshot"])]
        server, _, active = self.create("server", name, self.user_data(cfg), volumes, begin=started)
        row = self.result(server, cfg, 1500)
        want = {"torch": "2.8.0+cpu", "numpy": NUMPY[numpy].split("==")[1], **art["expect"]}
        if row["proof"] != want:
            raise RuntimeError(f"wrong computation: {row['proof']} != {want}"[:380])
        end = self.monotonic()
        self.rec("verified", id=key, stage=stage, variant=variant, active_s=active, total_s=end - started,
                 phases=row["phases"])  # fmt: skip
        return end

    def need(self, arm, builds, deploy, jobs=1):
        made = [size(arm, spec[3]) for spec in builds]
        per_vm = BOOT_GIB + (BASE_GIB + VARIANT_GIB if arm == "layer" else 0)
        return {
            "builders": min(jobs, len(builds)),
            "consumers": len(deploy),
            "volumes": 2 * len(builds) + (3 if arm == "layer" else 1) * len(deploy),
            "gib": BUILD_GIB * len(builds)
            + 2 * sum(made)
            + per_vm * len(deploy),  # an artifact is a volume and a snapshot; its builder disk stays
            "snapshots": len(builds),
        }

    def one_arm(self, rep, arm, jobs=1):
        key, made, live, failed = unit(rep, arm, jobs), {}, {}, None
        self.rec("arm_start", id=key, rep=rep, arm=arm, jobs=jobs)
        try:
            for stage, builds, deploy in stages(arm):
                self.admit(**self.need(arm, builds, deploy, jobs))
                t0 = self.monotonic()
                rows = self.build_all(key, rep, arm, builds, made, jobs)
                live.update({"base" if spec[3] is None else spec[3]: made[spec[0]] for spec in builds})
                ready, numpy = self.monotonic() - t0, builds[-1][5]
                ends = self.parallel(lambda v, s=stage, n=numpy: self.verify(key, s, v, live, n), deploy)
                done = max(ends) - t0
                self.clear(f"{key}-{stage}")
                for vid in self.cloud.owned_volumes(f"{key}-{stage}"):
                    self.attempt("consumer-volume", self.cloud.delete_volume, vid)
                for row in rows:  # after both times were taken: Ceph can need minutes to delete a volume
                    self.attempt("builder-boot", self.cloud.delete_volume, row.pop("boot"))
                    row["allocated_bytes"] = self.cloud.allocated(made[row["artifact"]]["volume"])
                self.rec("stage_result", id=key, rep=rep, arm=arm, jobs=jobs, stage=stage, ready_s=ready, verified_s=done,
                         vms=len(deploy), builds=rows,
                         live=sorted(n for n, a in made.items() if any(a is x for x in live.values())))  # fmt: skip
        except Stop:
            raise
        except Exception as error:
            failed = brief(error)
        self.rec("arm_result", id=key, rep=rep, arm=arm, jobs=jobs, failed=failed)
        if failed:
            self.save_consoles(key)
        self.clear(key)
        if failed:  # keep volumes and snapshots for diagnosis
            self.rec("retained", id=key, volumes=self.cloud.owned_volumes(key),
                     snapshots=[a.get("snapshot") for a in made.values()])  # fmt: skip
            return failed
        for art in reversed(made.values()):  # clones before the snapshot they came from
            self.attempt("snapshot", self.cloud.delete_snapshot, art["snapshot"])
            self.attempt("artifact", self.cloud.delete_volume, art["volume"])
        self.rec("arm_clean", id=key, servers=self.cloud.owned_servers(key), volumes=self.cloud.owned_volumes(key))
        return None

    def run(self, specs):
        """Start a repetition only when all of its arms can finish inside the window."""
        failures, slowest = 0, 0
        self.rec("builder", **self.cloud.builder_size())
        for rep in sorted({s["rep"] for s in specs}):
            self.hold(next_rep=rep)
            begin = self.monotonic()
            if self.end - self.clock() < 1.3 * (slowest or 5400) + 1800:
                self.rec("window_end", next_rep=rep)
                return "window_end"
            for spec in (s for s in specs if s["rep"] == rep):
                try:
                    failures += bool(self.one_arm(rep, spec["arm"], spec["jobs"]))
                except WindowEnd:  # the wait for quota used up the time; what this arm built is kept
                    self.rec("window_end", **spec)
                    return "window_end"
                if failures >= MAX_FAILED:
                    raise Stop(f"failure bound: {failures} failed arms")
            slowest = max(slowest, self.monotonic() - begin)
        return "complete"
