"""Offline tests for the B4 schedule, admission and concurrent batch driver (fake cloud)."""

import base64
import json
import sys
import tempfile
import threading
import time
import zlib
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import b4_concurrent as b4  # noqa: E402

PROOF = {"success": True, "framework_version": "2.8.0+cpu", "tensor_device": "cpu", "iterations": 10,
         "checked_elements": 1024**2, "checksum": 2 * 1024**3, "max_abs_error": 0}


class FakeCloud:
    def __init__(self, *, fail_batch=None, bad_parent=False, no_capacity=0):
        self.lock = threading.Lock()
        self.volumes, self.servers, self.cfg, self.snapshots = {}, {}, {}, {}
        self.counter = 0
        self.inflight = self.peak_inflight = self.peak_servers = 0
        self.fail_batch, self.bad_parent = fail_batch, bad_parent
        self.deleted = []
        self.no_capacity = no_capacity  # number of server requests refused with NoValidHost

    def next(self, prefix):
        with self.lock:
            self.counter += 1
            return f"{prefix}-{self.counter}"

    def preflight(self, cores, volumes):
        return {"cores": cores, "volumes": volumes}

    def volume(self, name, size, image=None, snapshot=None):
        vid = self.next("vol")
        with self.lock:
            self.volumes[vid] = {"name": name, "size": size, "image": image, "snapshot": snapshot}
        return vid

    def readonly(self, vid):
        self.volumes[vid]["ro"] = True

    def server(self, key, user_data, volumes, begin):
        with self.lock:
            self.inflight += 1
            self.peak_inflight = max(self.peak_inflight, self.inflight)
        time.sleep(0.05)
        text = base64.b64decode(user_data).decode().split("\n", 1)[1]
        files = json.loads(text)["write_files"]
        cfg = json.loads(files[0]["content"])
        sid = self.next("srv")
        with self.lock:
            self.inflight -= 1
            refuse = self.no_capacity > 0
            self.no_capacity -= refuse
            # Like Nova, a refused request still leaves an ERROR server owned by the campaign.
            self.servers[sid] = {"key": key, "volumes": volumes}
        if refuse:
            raise b4.NoCapacity("No valid host was found.")
        with self.lock:
            self.cfg[sid] = (cfg, key)
            self.peak_servers = max(self.peak_servers, len(self.servers))
        return sid, "host1", 1.5

    def console(self, sid):
        cfg, key = self.cfg[sid]
        row = {"nonce": cfg["nonce"], "arm": cfg["arm"], "ok": self.fail_batch is None or self.fail_batch not in key,
               "error": "boom", "proof": PROOF}
        return "B1RESULT " + base64.b64encode(zlib.compress(json.dumps(row).encode())).decode()

    def parent(self, vid):
        volume = self.volumes[vid]
        if volume["image"]:
            return {"image": "wrong" if self.bad_parent else volume["image"], "pool": "images", "snapshot": "snap"}
        return {"image": volume["snapshot"], "pool": "volumes", "snapshot": "x"} if volume.get("snapshot") else None

    def delete_server(self, sid):
        with self.lock:
            self.servers.pop(sid, None)
            self.deleted.append(sid)

    def delete_volume(self, vid):
        with self.lock:
            self.volumes.pop(vid, None)
            self.deleted.append(vid)

    def snapshot(self, vid):
        sid = self.next("snap")
        with self.lock:
            self.snapshots[sid] = vid
        return sid

    def delete_snapshot(self, sid):
        with self.lock:
            assert not any(v.get("snapshot") == sid for v in self.volumes.values()), "snapshot deleted before its clones"
            self.snapshots.pop(sid, None)
            self.deleted.append(sid)

    def list_owned(self):
        return list(self.servers), list(self.volumes), list(self.snapshots)


def orchestrator(cloud, ledger, end=10**9, clock=lambda: 0):
    store = cloud.volume("template-store", 12)
    orch = b4.Orchestrator(cloud, ledger, end=end, marker="bt-test", argv=["python"], build={"blob": "x", "blob_bytes": 1},
                           template_store=store, golden_image="img-golden", base_image="img-base", guest="print(1)",
                           keep=[store], clock=clock, sleep=lambda s: None)
    orch.store_snapshot = cloud.snapshot(store)
    return orch, store


def test_schedule_is_balanced_deterministic_and_pairs_first_before_repeat():
    batches = b4.schedule()
    assert batches == b4.schedule() and len(batches) == 60
    assert Counter((b["path"], b["c"], b["state"]) for b in batches) == Counter({(p, c, s): 5 for p in b4.PATHS for c in b4.CONCURRENCY for s in ("first", "repeat")})
    for i in range(0, 60, 2):
        assert batches[i]["state"] == "first" and batches[i + 1]["state"] == "repeat"
        assert {k: batches[i][k] for k in ("round", "path", "c")} == {k: batches[i + 1][k] for k in ("round", "path", "c")}
    assert [b["path"] for b in batches if b["round"] == 0][0] != [b["path"] for b in batches if b["round"] == 1][0]
    assert len({tuple(b["c"] for b in batches if b["round"] == r and b["path"] == "golden" and b["state"] == "first") for r in range(5)}) > 1


def test_requirement_exposes_store_clone_gap_and_admission_fails_closed():
    req = b4.requirement(b4.schedule())
    assert (req["vms"], req["boot_gib"], req["store_clone_gib"], req["total_cinder_gib"], req["peak_vms"]) == (140, 2800, 840, 3712, 4)
    for gib in (2800, 3711):
        try:
            b4.admit(req, 140, gib)
        except SystemExit as error:
            assert "owner approval" in str(error)
        else:
            raise AssertionError("budget overrun admitted")
    b4.admit(req, 140, 3712)
    try:
        b4.admit(req, 139, 9999)
    except SystemExit:
        pass
    else:
        raise AssertionError("VM overrun admitted")


def test_window_requires_hours_and_rejects_reserved_overlap():
    from calendar import timegm

    def at(text):
        return timegm(time.strptime(text, "%Y-%m-%dT%H:%M:%SZ"))

    reserved = (("2026-12-19T00:00:00Z", "2026-12-19T06:00:00Z"),)
    assert b4.window("2026-12-18T00:00:00Z", "2026-12-18T23:00:00Z", at("2026-12-18T01:00:00Z"), reserved) == at("2026-12-18T23:00:00Z")
    try:
        b4.window("2026-12-18T00:00:00Z", "2026-12-18T07:00:00Z", at("2026-12-18T00:00:01Z"), reserved)
    except ValueError as error:
        assert "remaining" in str(error)
    else:
        raise AssertionError("short window admitted")
    try:
        b4.window("2026-12-18T20:00:00Z", "2026-12-19T08:00:00Z", at("2026-12-18T20:00:00Z"), reserved)
    except ValueError as error:
        assert "overlaps" in str(error)
    else:
        raise AssertionError("overlap admitted")


def test_full_campaign_releases_everything_and_overlaps_each_batch():
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud()
        orch, store = orchestrator(cloud, Path(d) / "ledger.jsonl")
        orch.run(b4.schedule())
        assert not cloud.servers and list(cloud.volumes) == [store]
        assert cloud.peak_inflight == 4 and cloud.peak_servers == 4
        rows = [json.loads(x) for x in (Path(d) / "ledger.jsonl").read_text().splitlines()]
        assert Counter(r["event"] for r in rows)["valid"] == 140 and Counter(r["event"] for r in rows)["batch_valid"] == 60
        layer_stores = [v for v in rows if v["event"] == "volume" and v["key"].endswith("-store")]
        assert len(layer_stores) == 70 and all(v["snapshot"] == orch.store_snapshot for v in layer_stores)
        orch.cleanup()
        assert not cloud.snapshots and list(cloud.volumes) == [store]
        firsts = [r for r in rows if r["event"] == "batch_start" and r["state"] == "first"]
        repeats = [r for r in rows if r["event"] == "batch_start" and r["state"] == "repeat"]
        assert all(r["gap_s"] is not None for r in repeats) and len(firsts) == 30


def test_guest_failure_stops_later_batches_and_cleanup_removes_leftovers():
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud(fail_batch="r0-")
        orch, store = orchestrator(cloud, Path(d) / "ledger.jsonl")
        try:
            orch.run(b4.schedule())
        except b4.Stop as error:
            assert "guest failed" in str(error)
        else:
            raise AssertionError("campaign continued")
        assert cloud.servers, "failed batch leaves owned resources for cleanup"
        orch.cleanup()
        assert not cloud.servers and list(cloud.volumes) == [store] and not cloud.snapshots
        starts = [json.loads(x)["event"] for x in (Path(d) / "ledger.jsonl").read_text().splitlines()].count("batch_start")
        assert starts == 1


def test_no_capacity_batch_is_cleaned_and_rerun_as_a_fresh_measurement():
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud(no_capacity=1)
        orch, store = orchestrator(cloud, Path(d) / "ledger.jsonl")
        orch.run(b4.schedule()[:2])
        rows = [json.loads(x) for x in (Path(d) / "ledger.jsonl").read_text().splitlines()]
        events = Counter(r["event"] for r in rows)
        assert events["batch_no_capacity"] == 1 and events["batch_valid"] == 2
        first = rows[next(i for i, r in enumerate(rows) if r["event"] == "batch_start")]["id"]
        assert [r["id"] for r in rows if r["event"] == "batch_start"][:2] == [first, first], "same spec rerun"
        assert not cloud.servers and list(cloud.volumes) == [store], "refused batch left nothing behind"


def test_unproven_clone_and_window_exhaustion_stop():
    with tempfile.TemporaryDirectory() as d:
        orch, _ = orchestrator(FakeCloud(bad_parent=True), Path(d) / "a.jsonl")
        try:
            orch.run(b4.schedule())
        except b4.Stop as error:
            assert "unproven RBD clone" in str(error)
        else:
            raise AssertionError("bad parent admitted")
        cloud = FakeCloud()
        orch, _ = orchestrator(cloud, Path(d) / "b.jsonl", end=1000, clock=lambda: 0)
        try:
            orch.run(b4.schedule())
        except b4.Stop as error:
            assert "window exhausted" in str(error)
        assert len(cloud.volumes) == 1 and not cloud.servers


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


class _UnhashableQuota:
    """Mimics openstacksdk QuotaSet: item access, a usage mapping and __hash__ = None."""

    __hash__ = None

    def __init__(self, limits, usage):
        self._limits, self.usage = limits, usage

    def __getitem__(self, name):
        return self._limits[name]


def _sdk_cloud_with(compute, storage):
    import types

    cloud = b4.SdkCloud.__new__(b4.SdkCloud)
    cloud.auth_warnings = ()
    conn = types.SimpleNamespace(
        current_project_id="p",
        compute=types.SimpleNamespace(get_quota_set=lambda *a, **k: compute),
        block_storage=types.SimpleNamespace(get_quota_set=lambda *a, **k: storage))
    cloud.local = threading.local()
    cloud.local.conn = conn
    return cloud


def test_real_preflight_accepts_unhashable_quota_sets_and_refuses_shortfall(monkeypatch=None):
    import types

    sys.modules.setdefault("rbd_pair", types.ModuleType("rbd_pair"))
    sys.modules["rbd_pair"].wait_health = lambda extra_warnings=(): ["AUTH_INSECURE_KEYS_ALLOWED"]
    compute = _UnhashableQuota({"cores": 64, "instances": 40}, {"cores": 26, "instances": 4})
    storage = _UnhashableQuota({"volumes": 1000, "gigabytes": 10000}, {"volumes": 60, "gigabytes": 5186})
    assert _sdk_cloud_with(compute, storage).preflight(16, 4) == {"ceph_warnings": ["AUTH_INSECURE_KEYS_ALLOWED"]}
    short = _UnhashableQuota({"cores": 30, "instances": 40}, {"cores": 26, "instances": 4})
    try:
        _sdk_cloud_with(short, storage).preflight(16, 4)
    except b4.Stop as error:
        assert "cores" in str(error)
    else:
        raise AssertionError("shortfall must stop")
