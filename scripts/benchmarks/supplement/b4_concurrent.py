"""B4 reduced concurrent deployment: golden RBD vs Cinder layer, 1/2/4 VMs.

Per round and path, for each concurrency c in {1, 2, 4} (order shuffled by a
fixed seed): a first batch of c new VMs, then an immediate repeat batch of c
new VMs from the same artifact. 5 rounds x 2 paths x 7 VMs x 2 states = 140
VMs. Every VM is new (own boot volume; layer path: own RBD clone of the store),
so first vs repeat differs only in what the cluster has already served. Never
replays a failed request; any error stops launches and cleans up owned
resources (metadata marker + name prefix), verifying 404 for each.
"""

import base64
import json
import os
import random
import re
import sys
import threading
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

SEED = 20261217
PATHS = ("golden", "layer")
CONCURRENCY = (1, 2, 4)
ROUNDS = 5
BOOT_GIB = 20
STORE_GIB = 12
PREP_GIB = 40 + BOOT_GIB + STORE_GIB  # builder boot + golden + template store
CORES_PER_VM = 8
MIN_HOURS = 7  # estimate (prep ~1.8 h + 60 batches); no measurement exists yet
BATCH_MARGIN_S = 1500  # do not start a batch with less than this left (incl. cleanup)
CAPACITY_WAIT_S = 300  # after a NoValidHost batch (2026-12-18: 3 compute hosts down)
HARD_VM_LIMIT = 8  # approved simultaneous VM ceiling; this design peaks at max(CONCURRENCY)
SENTINEL = re.compile(r"B1RESULT ([A-Za-z0-9+/=]+)")


def schedule(seed=SEED):
    batches = []
    for rnd in range(ROUNDS):
        order = PATHS if rnd % 2 == 0 else PATHS[::-1]
        for path in order:
            sizes = list(CONCURRENCY)
            random.Random(f"{seed}:{rnd}:{path}").shuffle(sizes)
            for c in sizes:
                for state in ("first", "repeat"):
                    batches.append({"round": rnd, "path": path, "c": c, "state": state})
    return batches


def requirement(batches):
    vms = sum(b["c"] for b in batches)
    boot = vms * BOOT_GIB
    stores = sum(b["c"] for b in batches if b["path"] == "layer") * STORE_GIB
    return {"batches": len(batches), "vms": vms, "boot_gib": boot, "store_clone_gib": stores,
            "prep_gib": PREP_GIB, "total_cinder_gib": boot + stores + PREP_GIB,
            "peak_vms": max(b["c"] for b in batches), "peak_cores": max(b["c"] for b in batches) * CORES_PER_VM}


def admit(req, approved_vms, approved_gib):
    if req["peak_vms"] > HARD_VM_LIMIT:
        raise SystemExit("peak simultaneous VMs exceed the approved limit")
    if req["vms"] > approved_vms:
        raise SystemExit(f"needs {req['vms']} VMs, approved {approved_vms}")
    if req["total_cinder_gib"] > approved_gib:
        raise SystemExit(f"needs {req['total_cinder_gib']} GiB of new volumes, approved {approved_gib}: "
                         "explicit owner approval of the larger figure is required")


def window(start, end, now, reserved):
    def parse(value):
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()

    start, end = parse(start), parse(end)
    if not start <= now <= end - MIN_HOURS * 3600:
        raise ValueError(f"B4 needs {MIN_HOURS} h remaining in an approved window")
    if any(start < parse(r_end) and parse(r_start) < end for r_start, r_end in reserved):
        raise ValueError("B4 window overlaps a reserved operations window")
    return end


def valid_proof(proof):
    return (
        proof["success"] and proof["framework_version"] == "2.8.0+cpu" and proof["tensor_device"] == "cpu"
        and proof["iterations"] == 10 and proof["checked_elements"] == 1024**2
        and proof["checksum"] == 2 * 1024**3 and proof["max_abs_error"] == 0
    )


class Stop(Exception):
    pass


class NoCapacity(Exception):
    """Nova scheduling refused for lack of host capacity (NoValidHost)."""


class Orchestrator:
    """Cloud-agnostic batch driver; `cloud` supplies volume/server/delete primitives."""

    def __init__(self, cloud, ledger, *, end, marker, argv, build, template_store, golden_image, base_image,
                 guest, store_snapshot=None, keep=(), clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
        self.cloud, self.ledger_path = cloud, Path(ledger)
        self.end, self.marker, self.argv, self.build = end, marker, argv, build
        self.template_store, self.golden_image, self.base_image = template_store, golden_image, base_image
        self.guest, self.keep, self.store_snapshot = guest, set(keep), store_snapshot
        self.clock, self.monotonic, self.sleep = clock, monotonic, sleep
        self.lock = threading.Lock()
        self.last_proof = None

    def rec(self, event, **fields):
        with self.lock, self.ledger_path.open("a") as stream:
            print(json.dumps({"event": event, "marker": self.marker, "time_ns": time.time_ns(), **fields}, sort_keys=True),
                  file=stream, flush=True)
            os.fsync(stream.fileno())

    def user_data(self, cfg):
        payload = {"write_files": [{"path": "/opt/b1-input.json", "content": json.dumps(cfg), "permissions": "0600"},
                                   {"path": "/opt/b1-guest.py", "content": self.guest, "permissions": "0600"}],
                   "runcmd": [["python3", "/opt/b1-guest.py"]]}
        return base64.b64encode(("#cloud-config\n" + json.dumps(payload)).encode()).decode()

    def deadline(self, seconds):
        remaining = self.end - 1800 - self.clock()
        if remaining <= 0:
            raise TimeoutError("measurement deadline; begin cleanup")
        return min(seconds, remaining)

    def deploy(self, batch_id, path, index):
        key = f"{batch_id}-{index}"
        started, requested = self.monotonic(), time.time_ns()
        boot = self.cloud.volume(f"{key}-boot", BOOT_GIB, image=self.golden_image if path == "golden" else self.base_image)
        self.rec("volume", key=f"{key}-boot", id=boot, batch=batch_id)
        store = self.template_store
        volumes = [boot]
        if path == "layer":
            # Concurrent clones come from one protected Cinder snapshot, not from the live volume.
            store = self.cloud.volume(f"{key}-store", STORE_GIB, snapshot=self.store_snapshot)
            self.rec("volume", key=f"{key}-store", id=store, batch=batch_id, snapshot=self.store_snapshot)
            self.cloud.readonly(store)
            volumes.append(store)
        cfg = {"arm": path, "argv": self.argv, "store": store, "blob": self.build["blob"],
               "blob_bytes": self.build["blob_bytes"], "nonce": uuid.uuid4().hex}
        server, host, active_s = self.cloud.server(key, self.user_data(cfg), volumes, begin=started)
        self.rec("server", key=key, id=server, host=host, batch=batch_id, active_s=active_s)
        limit = self.monotonic() + self.deadline(1000)
        while self.monotonic() < limit:
            match = SENTINEL.search(self.cloud.console(server))
            seen = self.monotonic()
            if match:
                row = json.loads(zlib.decompress(base64.b64decode(match[1], validate=True)))
                if row["nonce"] != cfg["nonce"] or row["arm"] != path:
                    raise Stop("nonce mismatch")
                if not row["ok"]:
                    raise Stop("guest failed: " + row["error"])
                if not valid_proof(row["proof"]):
                    raise Stop("workload mismatch")
                total = seen - started
                self.rec("valid", key=key, batch=batch_id, total_s=total, active_s=active_s, request_ns=requested, host=host)
                return {"key": key, "server": server, "volumes": volumes, "start": started, "end": seen, "total_s": total}
            self.sleep(3)
        raise TimeoutError("no completed guest proof")

    def release(self, rows):
        def drop(row):
            self.cloud.delete_server(row["server"])
            for volume in row["volumes"]:
                self.cloud.delete_volume(volume)
            self.rec("released", key=row["key"], server=row["server"], volumes=row["volumes"])

        with ThreadPoolExecutor(len(rows)) as pool:
            for future in [pool.submit(drop, row) for row in rows]:
                future.result()

    def batch(self, spec, previous_end):
        c, path = spec["c"], spec["path"]
        batch_id = f"r{spec['round']}-{path[0]}{c}-{spec['state'][0]}"
        if self.end - self.clock() < BATCH_MARGIN_S:
            raise Stop("window exhausted; only complete rounds are analysable")
        check = self.cloud.preflight(c * CORES_PER_VM, 2 * c)
        self.rec("batch_start", id=batch_id, **spec, gap_s=None if previous_end is None else self.monotonic() - previous_end,
                 preflight=check)
        barrier = threading.Barrier(c)
        done, errors = [], []

        def work(i):
            try:
                barrier.wait(timeout=180)
                done.append(self.deploy(batch_id, path, i))
            except BaseException as error:  # noqa: BLE001 - every worker error must reach the stop path
                errors.append(f"{type(error).__name__}: {error}")
                barrier.abort()

        with ThreadPoolExecutor(c) as pool:
            for future in [pool.submit(work, i) for i in range(c)]:
                future.result()
        if errors:
            self.rec("batch_failed", id=batch_id, errors=errors)
            if all("NoCapacity" in e for e in errors):
                # Scheduling refusals only: drop what this batch created (earlier batches were
                # released; keep = template artifacts) and let run() retry the same spec.
                servers, volumes, _ = self.cloud.list_owned()
                for server in servers:
                    self.cloud.delete_server(server)
                for volume in volumes:
                    if volume not in self.keep:
                        self.cloud.delete_volume(volume)
                raise NoCapacity(batch_id)
            raise Stop(f"{batch_id}: {errors[0]}")
        for row in done:
            for volume, expected in zip(row["volumes"], (self.golden_image if path == "golden" else self.base_image, None), strict=False):
                parent = self.cloud.parent(volume)
                self.rec("clone", key=row["key"], volume=volume, parent=parent)
                if expected and (parent or {}).get("image") != expected:
                    raise Stop("unproven RBD clone")
        wall = max(r["end"] for r in done) - min(r["start"] for r in done)
        self.rec("batch_valid", id=batch_id, wall_s=wall, per_vm_s=sorted(r["total_s"] for r in done))
        end = max(r["end"] for r in done)
        self.release(done)
        return end

    def run(self, batches):
        previous = None
        for spec in batches:
            while True:
                try:
                    previous = self.batch(spec, previous)
                    break
                except NoCapacity as refused:
                    # A fresh batch after the wait is a new measurement; its gap_s records the delay.
                    self.rec("batch_no_capacity", id=str(refused))
                    self.sleep(CAPACITY_WAIT_S)

    def cleanup(self):
        servers, volumes, snapshots = self.cloud.list_owned()
        for server in servers:
            self.cloud.delete_server(server)
        for volume in volumes:
            if volume not in self.keep:
                self.cloud.delete_volume(volume)
        for snapshot in snapshots:
            self.cloud.delete_snapshot(snapshot)
        self.rec("orchestrator_clean", servers=servers, volumes=[v for v in volumes if v not in self.keep], snapshots=snapshots)


class SdkCloud:
    """OpenStack adapter. Each worker thread gets its own authenticated connection."""

    def __init__(self, marker, *, auth_warnings=()):
        import torch_pair as bench  # lazy: pulls in openstack and the Ceph read-only route

        self.bench, self.marker, self.auth_warnings = bench, marker, tuple(auth_warnings)
        self.local = threading.local()

    @property
    def c(self):
        if not hasattr(self.local, "conn"):
            import openstack

            conn = openstack.connect(connect_retries=8, cloud="openstack", interface="public", verify=True, api_timeout=60,
                                     block_storage_api_version="3.1")
            conn.authorize()
            if conn.current_project_id != self.bench.PROJECT:
                raise Stop("project mismatch")
            self.local.conn = conn
        return self.local.conn

    def preflight(self, cores, volumes):
        from rbd_pair import wait_health

        warnings = wait_health(extra_warnings=self.auth_warnings)
        compute = self.c.compute.get_quota_set(self.c.current_project_id, usage=True)
        storage = self.c.block_storage.get_quota_set(self.c.current_project_id, usage=True)
        # QuotaSet objects are unhashable (openstacksdk sets __hash__ = None), so they cannot be dict keys.
        need = (("cores", compute, cores), ("instances", compute, cores // CORES_PER_VM),
                ("volumes", storage, volumes), ("gigabytes", storage, volumes * BOOT_GIB))
        for name, quota, amount in need:
            limit, used = quota[name], quota.usage.get(name)
            if type(limit) is not int or type(used) is not int or (limit >= 0 and limit - used < amount):
                raise Stop(f"quota not available: {name}")
        return {"ceph_warnings": warnings}

    def volume(self, name, size, image=None, snapshot=None):
        full = f"{self.marker}-{name}"
        extra = {"imageRef": image} if image else {"snapshot_id": snapshot} if snapshot else {}
        obj = self.c.block_storage.create_volume(name=full, size=size, volume_type=self.bench.TYPE,
                                                 metadata={"palimpsest_proof": self.marker}, **extra)
        vid = str(uuid.UUID(obj.id))
        v = self.bench.until(lambda: self.c.block_storage.get_volume(vid), "available", 900)
        if v.project_id != self.bench.PROJECT or v.name != full or v.attachments or v.size != size or v.volume_type != "ceph_hdd":
            raise Stop("volume binding")
        return vid

    def readonly(self, vid):
        self.c.block_storage.set_volume_readonly(vid, True)

    def snapshot(self, vid):
        name = f"{self.marker}-store-snap"
        snap = self.c.block_storage.create_snapshot(volume_id=vid, name=name, metadata={"palimpsest_proof": self.marker})
        sid = str(uuid.UUID(snap.id))
        s = self.bench.until(lambda: self.c.block_storage.get_snapshot(sid), "available", 900)
        if s.volume_id != vid or s.name != name:
            raise Stop("snapshot binding")
        return sid

    def delete_snapshot(self, sid):
        s = self.c.block_storage.get_snapshot(sid)
        if (s.metadata or {}).get("palimpsest_proof") != self.marker or not s.name.startswith(self.marker):
            raise Stop("snapshot ownership")
        self.c.block_storage.delete_snapshot(sid, ignore_missing=False)
        self.bench.absence(self.c.block_storage.get_snapshot, sid)

    def server(self, key, user_data, volumes, begin):
        mapping = [{"uuid": vid, "source_type": "volume", "destination_type": "volume",
                    "boot_index": 0 if i == 0 else -1, "delete_on_termination": False} for i, vid in enumerate(volumes)]
        s = self.c.compute.create_server(name=f"{self.marker}-{key}", networks=[{"uuid": self.bench.NETWORK}],
                                         flavor_id=self.bench.CPU, user_data=user_data, block_device_mapping=mapping,
                                         metadata={"palimpsest_proof": self.marker})
        sid = str(uuid.UUID(s.id))
        try:
            s = self.bench.until(lambda: self.c.compute.get_server(sid), "active", 750)
        except RuntimeError:
            fault = (self.c.compute.get_server(sid).fault or {}).get("message", "")
            if "No valid host" in fault:
                raise NoCapacity(fault[:160]) from None
            raise
        if s.project_id != self.bench.PROJECT or {x["id"] for x in s.attached_volumes} != set(volumes):
            raise Stop("guest binding")
        return sid, s.host_id, time.monotonic() - begin

    def console(self, sid):
        return self.c.compute.get_server_console_output(sid, length=180)["output"]

    def parent(self, vid):
        info = self.bench.ceph("rbd", "--id", "cinder", "info", "volumes/volume-" + vid, "--format", "json")
        return info.get("parent")

    def delete_server(self, sid):
        s = self.c.compute.get_server(sid)
        if s.project_id != self.bench.PROJECT or (s.metadata or {}).get("palimpsest_proof") != self.marker:
            raise Stop("server ownership")
        self.c.compute.delete_server(sid, ignore_missing=False)
        self.bench.absence(self.c.compute.get_server, sid)

    def delete_volume(self, vid):
        v = self.bench.until(lambda: self.c.block_storage.get_volume(vid), "available", 600)
        if v.project_id != self.bench.PROJECT or (v.metadata or {}).get("palimpsest_proof") != self.marker or v.attachments:
            raise Stop("volume ownership")
        self.c.block_storage.delete_volume(vid, ignore_missing=False)
        self.bench.absence(self.c.block_storage.get_volume, vid)

    def list_owned(self):
        servers = [s.id for s in self.c.compute.servers(details=True) if s.project_id == self.bench.PROJECT
                   and (s.metadata or {}).get("palimpsest_proof") == self.marker]
        volumes = [v.id for v in self.c.block_storage.volumes(details=True) if v.project_id == self.bench.PROJECT
                   and (v.metadata or {}).get("palimpsest_proof") == self.marker]
        snapshots = [s.id for s in self.c.block_storage.snapshots(details=True)
                     if (s.metadata or {}).get("palimpsest_proof") == self.marker and s.name.startswith(self.marker)]
        return servers, volumes, snapshots


def prepare(trial):
    """Golden image and read-only layer store, same preparation as B1 (builder -> upload)."""
    from rbd_pair import until

    trial.boot_gib = BOOT_GIB
    trial.volume("build", 40, trial.base)
    gold = trial.volume("gold", BOOT_GIB, trial.base)
    store = trial.volume("store", STORE_GIB)
    sha = "cb9a8ba8137ab24e36bf1742cb79a1294bd374db570f09fc15a5e1318160db4e"
    wheel = f"https://download-r2.pytorch.org/whl/cpu/torch-2.8.0%2Bcpu-cp312-cp312-manylinux_2_28_x86_64.whl#sha256={sha}"
    build = trial.launch("build", {"arm": "builder", "gold": gold, "gold_gib": BOOT_GIB, "store": store, "wheel": wheel})
    trial.release()
    trial.remove("build")
    for vid in (store, gold):
        until(lambda vid=vid: trial.c.block_storage.get_volume(vid), "available")
    trial.intent("store-ro")
    trial.c.block_storage.set_volume_readonly(store, True)
    trial.ack()
    if str(trial.c.block_storage.get_volume(store).metadata.get("readonly")).lower() != "true":
        raise Stop("store not marked readonly")
    trial.intent("upload", volume=gold)
    resp = trial.c.block_storage.upload_volume_to_image(gold, trial.marker + "-gold", disk_format="raw",
                                                        container_format="bare", visibility="private")
    trial.image = str(uuid.UUID(resp["image_id"]))
    trial.ack(id=trial.image)
    img = until(lambda: trial.c.image.get_image(trial.image), "active", trial.measure_limit(5400))
    if img.owner != trial.bench_project or img.visibility != "private" or img.disk_format != "raw" or not (img.direct_url or "").startswith("rbd://"):
        raise Stop("golden raw RBD not proven")
    until(lambda: trial.c.block_storage.get_volume(gold), "available", trial.measure_limit(240))
    trial.record("prepared", bytes=img.size)
    return build, store


def main(argv):
    if argv == ["plan"]:
        print(json.dumps(requirement(schedule()), indent=2))
        return 0
    if len(argv) < 5 or argv[1] != "run-window" or "--approved-vms" not in argv or "--approved-gib" not in argv:
        raise SystemExit("usage: b4_concurrent.py OUT run-window START END --approved-vms N --approved-gib N [--accept-ceph-auth-warnings]")
    os.umask(0o077)
    import torch_pair as bench
    from palimpsest_local.benchmark_scenario_workloads import _python_argv

    admit(requirement(schedule()), int(argv[argv.index("--approved-vms") + 1]), int(argv[argv.index("--approved-gib") + 1]))
    try:
        end = window(argv[2], argv[3], time.time(), bench.C8_RESERVED)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    out = Path(argv[0])
    out.mkdir(mode=0o700, exist_ok=False)
    warn = "--accept-ceph-auth-warnings" in argv
    trial = bench.Trial(out, False, end=end, cpu_window=warn)
    trial.bench_project = bench.PROJECT
    orch = None
    try:
        build, store = prepare(trial)
        cloud = SdkCloud(trial.marker, auth_warnings=trial.auth_warnings)
        arg = _python_argv("torch-cpu", {"timeout_seconds": 300, "matrix_size": 1024, "iterations": 10})
        orch = Orchestrator(cloud, out / "ledger.jsonl", end=end, marker=trial.marker, argv=arg, build=build,
                            template_store=store, golden_image=trial.image, base_image=bench.BASE,
                            guest=bench.GUEST.decode(), keep=[store, trial.vols["gold"]])
        orch.rec("intent", op="store-snapshot", volume=store)
        orch.store_snapshot = cloud.snapshot(store)
        orch.rec("snapshot", id=orch.store_snapshot, volume=store)
        orch.run(schedule())
    except BaseException as error:
        planned_end = isinstance(error, Stop) and str(error).startswith("window exhausted")
        if not planned_end:
            # Owner policy (2026-12-18): on a problem delete VMs, keep every volume/snapshot for troubleshooting.
            trial.retain_after_failure(error)
            raise
    if orch is not None:
        orch.cleanup()
    trial.finish()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
