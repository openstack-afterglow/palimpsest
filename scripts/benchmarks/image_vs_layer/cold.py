"""Empty-cache build -> deploy -> computation, repeated. Every repetition rebuilds everything it deploys.

layer         fresh builder VM: pip install -> SquashFS layer -> snapshot -> N VMs clone it -> compute
golden        fresh builder VM: pip install into a fresh OS volume -> Glance upload -> N VMs boot it -> compute
snapshot-golden  the same build -> snapshot instead of upload -> N VMs boot clones of it -> compute
docker-layer  fresh builder VM: Docker Hub layers -> one SquashFS layer -> snapshot -> N VMs clone it -> compute
docker-pull   no build: N plain VMs install Docker, each pulls the same image from Docker Hub -> compute

"Empty cache" = new VMs, new volumes, new image, no pip or Docker cache. The caches of the storage servers, the base
OS image already in Glance and upstream CDNs are not flushed.
"""

import threading
import uuid

from .campaign import BOOT_GIB, BUILD_GIB, STEP_S, STORE_GIB, WHEEL, Campaign, brief
from .cloud import Stop, WindowEnd
from .diskio import usage

# Resources are found by name prefix, so no arm name may be another arm's name plus "-...".
ARMS = ("layer", "golden", "snapshot-golden", "docker-layer", "docker-pull")
GOLDEN = ("golden", "snapshot-golden")  # the guest runs the same build and the same computation for both
DEFAULT_ARMS = ("layer", "golden", "docker-layer")
PULL_GIB = 40  # the unpacked CUDA image plus its download does not fit 20 GiB comfortably
DOCKER_REF = "docker.io/pytorch/pytorch@sha256:dab81780fd94483b67b4b5679cc0024939b08e48540d39476d284cb29002ed69"
MAX_FAILED_ARMS, MAX_ROW, MAX_LEAKS = 12, 3, 3
OBSERVE_TRIES, RETRY_S = 3, 30
ARTIFACT_FORMAT = 1  # raise it when a changed guest builds something that `rounds` must not mix with older artifacts
NO_ARTIFACT = ("docker-pull", "direct")  # nothing is built or published before the VMs start
INTERRUPTED = brief(Stop("interrupted"))  # other `Stop` errors, such as a failed identity check, are real failures


def order(rep, arms):
    """Rotate every second repetition and reverse the one between: each arm runs before each other arm equally often."""
    turn = rep // 2 % len(arms)
    row = [*arms[turn:], *arms[:turn]]
    return row[::-1] if rep % 2 else row


def plan(reps, arms, start=0):
    return [{"rep": r, "arm": a} for r in range(start, reps) for a in order(r, arms)]


def valid(proof, arm):
    want = "2.8.0+cpu" if arm in ("layer", *GOLDEN) else "2.8.0+cu126"
    return (
        proof["success"]
        and proof["framework_version"] == want
        and proof["tensor_device"] == "cpu"
        and proof["iterations"] == 10
        and proof["checked_elements"] == 1024**2
        and proof["checksum"] == 2 * 1024**3
        and proof["max_abs_error"] == 0
    )


class Cold(Campaign):
    PACKAGES = {
        "build-layer": ["python3-venv", "squashfs-tools"],
        "build-golden": ["python3-venv", "cloud-guest-utils"],
        "build-docker-layer": ["skopeo", "umoci", "squashfs-tools"],
        "docker-pull": ["docker.io"],
    }

    WHEEL, BOOT = WHEEL, BOOT_GIB
    valid = staticmethod(valid)

    def __init__(self, *a, consumers, **k):
        super().__init__(*a, **k)
        self.consumers, self.leaks = consumers, 0

    def make(self, key, arm, art, mark):
        """Build one artifact and publish it: a Glance image for golden, a volume snapshot for a layer."""
        t0 = self.monotonic()
        boot = self.create("volume", f"{key}-build", BUILD_GIB, image=self.base_image)
        golden = arm in GOLDEN
        gib = self.BOOT if golden else STORE_GIB
        art["target"] = self.create("volume", f"{key}-target", gib, image=self.base_image if golden else None)
        cfg = {
            "arm": "build-golden" if golden else "build-" + arm,
            "target_gib": gib,
            "wheel": self.WHEEL,
            "ref": DOCKER_REF,
            **self.install_options(),
        }
        row = self.build(f"{key}-build", cfg, boot, art["target"], 5400)
        art["boot"] = boot  # deleted after the measurement: Ceph can take minutes, which are not part of a build
        art.update({k: row[k] for k in ("blob", "blob_bytes", "tree") if k in row})
        mark["built_s"] = self.monotonic() - t0
        self.installed(row)
        kept = ("phases", "payload_bytes", "blob_bytes", "download_bytes", "tree", "blob", "packages")
        self.rec("built", id=key, **{k: row[k] for k in kept if k in row})
        if arm == "golden":
            art["image"], attempts = self.create("upload", art["target"], key, self.rec, self.deadline)
            self.rec("uploaded", id=key, attempts=attempts)
        else:
            if golden:
                self.cloud.settled(art["target"])
            else:
                self.cloud.readonly(art["target"])
            art["snapshot"] = self.create("snapshot", art["target"])

    def install_options(self):
        """Further guest options of every installation."""
        return {}

    def installed(self, row):
        """Check what an installation reported."""

    def facts(self, row):
        """Further ledger fields of a verified VM."""
        return {}

    def origin(self, arm, art):
        """What a consumer's boot volume is cloned from."""
        if arm == "snapshot-golden":
            return {"snapshot": art["snapshot"]}
        return {"image": art["image"] if arm == "golden" else self.base_image}

    def consume(self, name, arm, art):
        """Create one VM from the artifact and wait for its verified computation."""
        started = self.monotonic()
        boot = self.create(
            "volume",
            f"{name}-boot",
            PULL_GIB if arm == "docker-pull" else self.BOOT,
            **self.origin(arm, art),
        )
        cfg = {
            "arm": "golden" if arm in GOLDEN else arm,
            "nonce": uuid.uuid4().hex,
            "argv": self.argv,
            "ref": DOCKER_REF,
        }
        if arm == "direct":
            cfg.update(wheel=self.WHEEL, **self.install_options())
        volumes = [boot]
        if arm in ("layer", "docker-layer"):
            store = self.create("volume", f"{name}-store", STORE_GIB, snapshot=art["snapshot"])
            self.cloud.readonly(store)
            volumes.append(store)
            cfg.update(store=store, store_gib=STORE_GIB, blob=art["blob"], blob_bytes=art["blob_bytes"])
        cfg["disks"] = dict(zip(("boot", "layer"), volumes, strict=False))
        server, host, active = self.create("server", name, self.user_data(cfg), volumes, begin=started)
        row = self.result(server, cfg, 3600 if arm == "docker-layer" or arm in NO_ARTIFACT else 1000)
        if not self.valid(row["proof"], arm):
            raise RuntimeError("workload mismatch")
        end = self.monotonic()
        if arm == "direct":
            self.installed(row)
        io, why = usage(row.get("io"), cfg["disks"])  # unusable counters do not make the computation wrong
        self.rec("consumer_valid", io=io, io_error=why, key=name, arm=arm, server=server, volumes=volumes, host=host, active_s=active,
                 total_s=end - started, phases=row["phases"], compute_s=row["proof"]["elapsed_seconds"], **self.facts(row))  # fmt: skip
        return {"key": name, "server": server, "volumes": volumes, "end": end, "total_s": end - started}

    def deploy(self, key, arm, art, count):
        """Start `count` VMs together. A failed VM is recorded and returned as its name, not raised."""
        barrier = threading.Barrier(count)

        self.failures = set()

        def work(i):
            try:
                barrier.wait(timeout=180)
                return self.consume(f"{key}-{i}", arm, art)
            except Exception as error:
                self.failures.add(brief(error))
                self.rec("consumer_failed", key=f"{key}-{i}", error=brief(error))
                return f"{key}-{i}"

        rows = self.parallel(work, range(count))
        return [r for r in rows if isinstance(r, dict)], [r for r in rows if isinstance(r, str)]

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

    def record_parents(self, rows):
        """Proof of what was cloned. Taken after the measurement."""
        parent = {}
        for row in rows:
            for volume in row["volumes"]:
                if "unverified" not in parent:  # Ceph out of reach: do not keep the VMs of this batch waiting
                    parent = self.lineage(volume) or {}
                self.rec("clone", key=row["key"], volume=volume, parent=parent)

    def need(self, arm):
        per_vm = (
            PULL_GIB if arm == "docker-pull" else self.BOOT + (STORE_GIB if arm in ("layer", "docker-layer") else 0)
        )
        # A snapshot counts like a second volume.
        artifact = {"golden": self.BOOT, "snapshot-golden": 2 * self.BOOT}.get(arm, 2 * STORE_GIB)
        artifact = 0 if arm in NO_ARTIFACT else artifact
        return {
            "builders": 1,
            "consumers": self.consumers,
            "volumes": 2 + 2 * self.consumers,
            "gib": BUILD_GIB + artifact + per_vm * self.consumers,
            "snapshots": 1,
        }

    def one_arm(self, spec, seconds=STEP_S):
        rep, arm = spec["rep"], spec["arm"]
        key, art, failed, done, mark, stopped = f"c{rep}-{arm}", {}, None, [], {}, False
        self.admit(seconds, **self.need(arm))
        t0 = self.monotonic()
        self.rec("arm_start", id=key, **spec)
        try:
            if arm not in NO_ARTIFACT:
                self.make(key, arm, art, mark)
            mark["artifact_ready_s"] = self.monotonic() - t0
            done, bad = self.deploy(key, arm, art, self.consumers)
            if bad:
                stopped = self.failures == {INTERRUPTED}
                failed = f"{len(bad)} of {self.consumers} consumers failed"
            else:
                mark["all_computed_s"] = max(r["end"] for r in done) - t0
        except Exception as error:
            failed, stopped = brief(error), brief(error) == INTERRUPTED
        # Interrupted: a stop request is the only reason. A VM that failed by itself makes it a real failure.
        self.rec("arm_result", id=key, **spec, ok=len(done), requested=self.consumers, failed=failed,
                 interrupted=self.cloud.stopping and stopped, **mark)  # fmt: skip
        self.rec("published", id=key, **{k: art.get(k) for k in ("target", "snapshot", "image")})
        self.record_parents(done)
        if failed:
            self.save_consoles(key)
        self.clear(key)
        try:
            self.tidy(key, art, failed)
        except Exception as error:  # the measurement is already recorded; a stuck delete must not end the campaign
            self.leaks += 1
            self.rec("leaked", id=key, error=brief(error, 300), volumes=self.cloud.owned_volumes(key))
            if self.leaks >= MAX_LEAKS:
                raise Stop(f"cleanup failed after {MAX_LEAKS} arms") from error
        return failed

    def tidy(self, key, art, failed):
        """Success removes everything this arm made. Failure keeps all but its VMs for diagnosis."""
        if failed:
            self.rec("retained", id=key, volumes=self.cloud.owned_volumes(key), image=art.get("image"),
                     snapshot=art.get("snapshot"))  # fmt: skip
            return
        for vid in self.cloud.owned_volumes(key):
            if vid != art.get("target"):
                self.cloud.delete_volume(vid)
        if art.get("snapshot"):
            self.cloud.delete_snapshot(art["snapshot"])
        if art.get("image"):
            for iid in self.cloud.owned_images(key):  # also the image of a failed first upload
                self.cloud.delete_image(iid, key)
        if art.get("target"):
            self.cloud.delete_volume(art["target"])
        self.rec("arm_clean", id=key, servers=self.cloud.owned_servers(key), volumes=self.cloud.owned_volumes(key))

    def run(self, specs):
        failures, row, spent, rep = 0, {}, {}, None
        for spec in specs:
            arm = spec["arm"]
            if spec["rep"] != rep:
                rep = spec["rep"]
                self.hold(next_rep=rep)
            if row.get(arm, 0) >= MAX_ROW:
                self.rec("arm_skipped", **spec, reason=f"{MAX_ROW} consecutive failures")
                continue
            begin = self.monotonic()
            try:
                failed = self.one_arm(spec, 1.3 * spent.get(arm, 2400) + STEP_S)
            except WindowEnd:
                self.rec("window_end", **spec)
                return "window_end"
            spent[arm] = max(spent.get(arm, 0), self.monotonic() - begin)
            row[arm] = row.get(arm, 0) + 1 if failed else 0
            failures += bool(failed)
            if failures >= MAX_FAILED_ARMS:
                raise Stop(f"failure bound: {failures} failed arms")
        return "complete"
