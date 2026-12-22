"""Empty-cache build -> deploy -> computation, repeated. Every repetition rebuilds everything it deploys.

Arms: layer        fresh builder VM: pip install -> squashfs layer -> snapshot -> N VMs clone it -> compute
      golden       fresh builder VM: pip install into a fresh OS volume -> Glance upload -> N VMs boot it -> compute
      docker-layer fresh builder VM: Docker Hub layers -> one squashfs layer -> snapshot -> N VMs clone it -> compute
      docker-pull  no build: N plain VMs install Docker, each pulls the same image from Docker Hub -> compute
"Empty cache" = new builder/consumer VMs, new volumes, new image, no pip/Docker cache. Shared Ceph OSD caches, the
Ubuntu base image already in Glance and upstream CDNs are NOT flushed (shared production cluster).
Usage: cold.py plan|run OUT REPS CONSUMERS HOURS [ARM,ARM...] [START_REP]
"""
import base64
import binascii
import contextlib
import json
import os
import re
import runpy
import sys
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import rounds
import small
from small import EXP, FLAVOR, ROOT, b4

ARMS = ("layer", "golden", "docker-layer", "docker-pull")
BUILD_FLAVOR = "20de6a71-1b81-4d7a-a36e-57f57bf218a7"  # cpu.8c_16g, same builder as the earlier runs
BUILD_CORES, BUILD_GIB, BOOT, STORE = 8, 40, b4.BOOT_GIB, b4.STORE_GIB
PULL_BOOT = 40  # the unpacked CUDA image plus its download does not fit 20 GiB comfortably
MAX_FAILED_ARMS, MAX_ROW = 12, 3
PACKAGES = {"build-layer": ["python3-venv", "squashfs-tools"], "build-golden": ["python3-venv", "cloud-guest-utils"],
            "build-docker-layer": ["skopeo", "umoci", "squashfs-tools"], "docker-pull": ["docker.io"]}


def plan(reps, arms, start=0):
    return [{"rep": r, "arm": a} for r in range(start, reps) for a in arms[r % len(arms):] + arms[:r % len(arms)]]


def valid(proof, arm):
    want = "2.8.0+cpu" if arm in ("layer", "golden") else "2.8.0+cu126"
    return (proof["success"] and proof["framework_version"] == want and proof["tensor_device"] == "cpu"
            and proof["iterations"] == 10 and proof["checked_elements"] == 1024**2
            and proof["checksum"] == 2 * 1024**3 and proof["max_abs_error"] == 0)


class Cold(rounds.Rounds):
    def __init__(self, *a, wheel, ref, consumers, **k):
        super().__init__(*a, build={}, template_store=None, golden_image=None, **k)
        self.wheel, self.ref, self.consumers = wheel, ref, consumers

    def data(self, cfg):
        body = json.loads(base64.b64decode(self.user_data(cfg)).decode().split("\n", 1)[1])
        if cfg["arm"] in PACKAGES:
            body.update(package_update=True, packages=PACKAGES[cfg["arm"]])
        return base64.b64encode(("#cloud-config\n" + json.dumps(body)).encode()).decode()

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

    def builder(self, key, arm, art):
        """Return the finished builder's guest row; leave only the built volume behind."""
        boot = self.cloud.volume(f"{key}-build", BUILD_GIB, image=self.base_image)
        gib = BOOT if arm == "golden" else STORE
        art["target"] = self.cloud.volume(f"{key}-target", gib, image=self.base_image if arm == "golden" else None)
        cfg = {"arm": "build-" + arm, "nonce": uuid.uuid4().hex, "target": art["target"], "target_gib": gib,
               "wheel": self.wheel, "ref": self.ref}
        with self.cloud.build_flavor():
            server, _, _ = self.cloud.server(f"{key}-build", self.data(cfg), [boot], begin=self.monotonic())
        limit = self.monotonic() + self.deadline(900)
        # A cloned root must not be attached before Linux chose its own root filesystem.
        while "B1ATTACH " + cfg["nonce"] not in self.cloud.console(server):
            if self.monotonic() > limit:
                raise TimeoutError("builder did not request its volume")
            self.sleep(3)
        self.cloud.attach(server, art["target"])
        row = self.result(server, cfg, 5400)
        self.cloud.delete_server(server)
        self.cloud.delete_volume(boot)
        return row

    def consumer(self, key, arm, i, art):
        started, name = self.monotonic(), f"{key}-{i}"
        boot = self.cloud.volume(f"{name}-boot", PULL_BOOT if arm == "docker-pull" else BOOT,
                                 image=art["image"] if arm == "golden" else self.base_image)
        cfg = {"arm": arm, "nonce": uuid.uuid4().hex, "argv": self.argv, "ref": self.ref}
        volumes = [boot]
        if arm in ("layer", "docker-layer"):
            store = self.cloud.volume(f"{name}-store", STORE, snapshot=art["snapshot"])
            self.cloud.readonly(store)
            volumes.append(store)
            cfg.update(store=store, store_gib=STORE, blob=art["blob"], blob_bytes=art["blob_bytes"])
        server, host, active = self.cloud.server(name, self.data(cfg), volumes, begin=started)
        row = self.result(server, cfg, 3600 if arm.startswith("docker") else 1000)
        if not valid(row["proof"], arm):
            raise RuntimeError("workload mismatch")
        end = self.monotonic()
        self.rec("consumer_valid", key=name, arm=arm, host=host, active_s=active, total_s=end - started,
                 phases=row["phases"], compute_s=row["proof"]["elapsed_seconds"])
        return {"end": end}

    def one_arm(self, spec):
        rep, arm = spec["rep"], spec["arm"]
        key, art, failed, done, mark = f"c{rep}-{arm}", {}, None, [], {}
        self.admit_cold()
        t0 = self.monotonic()
        self.rec("arm_start", id=key, **spec)
        try:
            if arm != "docker-pull":
                row = self.builder(key, arm, art)
                art.update({k: row[k] for k in ("blob", "blob_bytes") if k in row})
                mark["built_s"] = self.monotonic() - t0
                kept = ("phases", "payload_bytes", "blob_bytes", "download_bytes", "tree", "blob")
                self.rec("built", id=key, **{k: row[k] for k in kept if k in row})
                if arm == "golden":
                    art["image"], attempts = self.cloud.upload(art["target"], key, self.rec)
                    self.rec("uploaded", id=key, attempts=attempts)
                else:
                    self.cloud.readonly(art["target"])
                    art["snapshot"] = self.cloud.snapshot(art["target"])
            mark["artifact_ready_s"] = self.monotonic() - t0
            barrier = threading.Barrier(self.consumers)

            def work(i):
                try:
                    barrier.wait(timeout=180)
                    return self.consumer(key, arm, i, art)
                except Exception as error:
                    self.rec("consumer_failed", key=f"{key}-{i}", error=f"{type(error).__name__}: {error}"[:500])

            with ThreadPoolExecutor(self.consumers) as pool:
                done = [r for r in pool.map(work, range(self.consumers)) if r]
            if len(done) == self.consumers:
                mark["all_computed_s"] = max(r["end"] for r in done) - t0
            else:
                failed = f"{self.consumers - len(done)} of {self.consumers} consumers failed"
        except Exception as error:
            failed = f"{type(error).__name__}: {error}"[:500]
        self.rec("arm_result", id=key, **spec, ok=len(done), requested=self.consumers, failed=failed, **mark)
        try:
            self.tidy(key, art, failed)
        except Exception as error:  # the measurement is already recorded; a stuck delete must not end the campaign
            self.leaks = getattr(self, "leaks", 0) + 1
            self.rec("leaked", id=key, error=f"{type(error).__name__}: {error}"[:300], volumes=self.cloud.owned_volumes(key))
            if self.leaks >= 3:
                raise b4.Stop("cleanup failed after three arms") from error
        return failed

    def tidy(self, key, art, failed):
        """Success removes everything this arm made. Failure removes VMs, keeps volumes and image for diagnosis."""
        for sid in self.cloud.owned_servers(key):
            if failed:
                try:
                    (self.out / f"console-{key}-{sid[:8]}.txt").write_text(self.cloud.console(sid) or "")
                except Exception as error:
                    self.rec("console_unavailable", key=key, error=str(error)[:200])
            self.cloud.delete_server(sid)
        if failed:
            self.rec("retained", id=key, volumes=self.cloud.owned_volumes(key), image=art.get("image"),
                     snapshot=art.get("snapshot"))
            return
        for vid in self.cloud.owned_volumes(key):
            if vid != art.get("target"):
                self.cloud.delete_volume(vid)
        if art.get("snapshot"):
            self.cloud.delete_snapshot(art["snapshot"])
        if art.get("image"):
            self.cloud.delete_image(art["image"], key)
        if art.get("target"):
            self.cloud.delete_volume(art["target"])
        self.rec("arm_clean", id=key, servers=self.cloud.owned_servers(key), volumes=self.cloud.owned_volumes(key))

    def admit_cold(self):
        for n in range(rounds.ADMIT_TRIES):
            try:
                return self.cloud.preflight(BUILD_CORES + self.consumers, 2 + 2 * self.consumers)
            except Exception as error:
                self.rec("admission_wait", attempt=n + 1, error=f"{type(error).__name__}: {error}"[:300])
                self.sleep(rounds.ADMIT_WAIT_S)
        raise b4.Stop("admission refused for an hour")

    def run_cold(self, specs):
        failures, row, spent = 0, {}, {}
        for spec in specs:
            arm = spec["arm"]
            if row.get(arm, 0) >= MAX_ROW:
                self.rec("arm_skipped", **spec, reason=f"{MAX_ROW} consecutive failures")
                continue
            if self.end - self.clock() < 1.3 * spent.get(arm, 2400) + 2700:
                self.rec("window_end", **spec)
                return "window_end"
            begin = self.monotonic()
            failed = self.one_arm(spec)
            spent[arm] = max(spent.get(arm, 0), self.monotonic() - begin)
            row[arm] = row.get(arm, 0) + 1 if failed else 0
            failures += bool(failed)
            if failures >= MAX_FAILED_ARMS:
                raise b4.Stop(f"failure bound: {failures} failed arms")
        return "complete"


class Cloud(rounds.Cloud):
    @contextlib.contextmanager
    def build_flavor(self):  # no consumer runs while a builder is created
        self.bench.CPU = BUILD_FLAVOR
        try:
            yield
        finally:
            self.bench.CPU = FLAVOR

    def attach(self, server, volume):
        self.c.compute.create_volume_attachment(server, volume_id=volume)

    def upload(self, volume, key, rec):
        """Cinder -> Glance raw. One fresh retry is allowed after a broken stream; its time counts."""
        store, image = self.c.block_storage, self.c.image
        for attempt in (1, 2):
            self.bench.until(lambda: store.get_volume(volume), "available", 900)
            reply = store.upload_volume_to_image(volume, f"{self.marker}-{key}", disk_format="raw",
                                                 container_format="bare", visibility="private")
            iid = str(uuid.UUID(reply["image_id"]))
            try:
                img = self.bench.until(lambda iid=iid: image.get_image(iid), "active", 5400)
                if img.owner != self.bench.PROJECT or img.disk_format != "raw" or not (img.direct_url or "").startswith("rbd://"):
                    raise RuntimeError("golden raw RBD not proven")
                self.bench.until(lambda: store.get_volume(volume), "available", 900)
                return iid, attempt
            except Exception as error:
                rec("upload_failed", id=key, attempt=attempt, image=iid, error=f"{type(error).__name__}: {error}"[:300])
        raise RuntimeError("golden upload failed twice")

    def delete_image(self, iid, key):
        img = self.c.image.get_image(iid)
        if img.owner != self.bench.PROJECT or img.name != f"{self.marker}-{key}" or img.visibility != "private":
            raise b4.Stop("image ownership")
        self.c.image.delete_image(iid, ignore_missing=False)
        self.bench.absence(self.c.image.get_image, iid)

    def _prefixed(self, rows, key):
        return [r.id for r in rows if r.name.startswith(f"{self.marker}-{key}-") and r.project_id == self.bench.PROJECT
                and (r.metadata or {}).get("palimpsest_proof") == self.marker]

    def owned_servers(self, key):
        return self._prefixed(self.c.compute.servers(details=True), key)

    def owned_volumes(self, key):
        return self._prefixed(self.c.block_storage.volumes(details=True), key)


def main(argv):
    mode, out, reps, consumers, hours = argv[0], ROOT / argv[1], int(argv[2]), int(argv[3]), float(argv[4])
    arms = tuple(argv[5].split(",")) if len(argv) > 5 else ARMS
    specs = plan(reps, arms, int(argv[6]) if len(argv) > 6 else 0)
    if set(arms) - set(ARMS) or not 1 <= consumers <= b4.HARD_VM_LIMIT:
        raise SystemExit("bad arms or consumer count")
    now = time.time()
    end = now + hours * 3600
    runpy.run_path(str(EXP / "b4-20261221b/run.py"), run_name="b4run")["c8_approval_overlap"](now, end)
    harness = Path(b4.__file__).read_text()
    wheel = (re.search(r'"(https://download-r2\.pytorch\.org/whl/cpu/torch-2\.8\.0[^"]+=)\{sha\}"', harness)[1]
             + re.search(r'sha = "([0-9a-f]{64})"', harness)[1])
    ref = "docker.io/pytorch/pytorch@" + (ROOT / "pytorch-image-digest.txt").read_text().strip()
    if mode == "plan":
        print(json.dumps({"arms": len(specs), "consumer_vms": len(specs) * consumers, "first": specs[:8],
                          "wheel": wheel[:60], "ref": ref[:40]}))
        return 0
    os.umask(0o077)
    fd = small.lock()
    import torch_pair as bench
    from palimpsest_local.benchmark_scenario_workloads import _python_argv

    bench.CPU = FLAVOR
    marker = "bs-" + uuid.uuid4().hex[:12]
    source = (ROOT / "small.py").read_text()
    keyword, attribute = re.search(r"(auth_\w+)=bench\.(\w+)", source).groups()
    cloud = Cloud(marker, **{keyword: getattr(bench, attribute)})
    out.mkdir(mode=0o700)
    argv_ = _python_argv("torch-cpu", {"timeout_seconds": 300, "matrix_size": 1024, "iterations": 10})
    orch = Cold(cloud, out / "ledger.jsonl", end=end, marker=marker, out=out, base_image=bench.BASE, argv=argv_,
                guest=(ROOT / "cold_guest.py").read_text(), wheel=wheel, ref=ref, consumers=consumers)
    orch.rec("begin", reps=reps, arms=arms, consumers=consumers, consumer_flavor=FLAVOR, builder_flavor=BUILD_FLAVOR, ref=ref)
    status = "failed"
    try:
        status = orch.run_cold(specs)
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
