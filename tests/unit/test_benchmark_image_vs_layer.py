"""Offline tests: a fake cloud that tracks volume contents and enforces clone and snapshot dependencies."""

import ast
import base64
import csv
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import types
import zlib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "scripts/benchmarks/image_vs_layer"
sys.path.append(str(PACKAGE.parent))

from image_vs_layer import campaign, cli, cloud, cold, diskio, gpu, report, reuse, rounds, settings  # noqa: E402

SITE = {
    "schema": settings.SCHEMA,
    "project_id": "0" * 31 + "1",
    "network_id": "00000000-0000-0000-0000-000000000002",
    "volume_type_id": "00000000-0000-0000-0000-000000000003",
    "volume_type_name": "fake",
    "base_image_id": "00000000-0000-0000-0000-000000000004",
    "consumer_flavor_id": "00000000-0000-0000-0000-000000000005",
    "builder_flavor_id": "00000000-0000-0000-0000-000000000006",
    "max_vms": 4,
    "approved_until": "2027-01-02T00:00:00Z",
}


class Fake:
    marker = "m"
    packages = cold.Cold.PACKAGES

    def adjust(self, key, cfg, row):
        """What a special guest reports differently."""

    def __init__(self, bad=(), stuck=None):
        self.bad, self.stuck, self.tries = set(bad), stuck or {}, {}
        self.n, self.lock, self.partial, self.needs = 0, threading.Lock(), set(), []
        self.v, self.s, self.snap, self.img, self.builders = {}, {}, {}, {}, 0
        self.stopping, self.immortal, self.peak = False, set(), 0

    def new(self, table, kind, value):
        with self.lock:
            self.n += 1
            table[f"{kind}{self.n:09d}"] = value
            return f"{kind}{self.n:09d}"

    def preflight(self, **need):
        self.needs.append(need)
        return {}

    def volume(self, name, size, image=None, snapshot=None):
        content = dict(self.v[self.snap[snapshot]]["content"]) if snapshot in self.snap else {}
        return self.new(
            self.v, "v", {"name": name, "size": size, "parent": snapshot or image, "content": content, "ro": False}
        )

    def builder_size(self):
        return {"flavor": "f", "vcpus": 8, "ram_mib": 16384}

    def readonly(self, vid):
        self.v[vid]["ro"] = True

    def settled(self, vid):
        assert vid in self.v

    def storage_state(self):
        return {"checks": [], "pgs": {"active+clean": 1}}

    def allocated(self, vid):
        return self.v[vid]["size"]

    def parent(self, vid):
        return {"image": self.v[vid]["parent"]}

    def snapshot(self, vid):
        return self.new(self.snap, "p", vid)

    def upload(self, vid, key, rec, deadline):
        return self.new(self.img, "i", key), 1

    def server(self, key, user_data, volumes, begin, *, builder=False):
        body = json.loads(base64.b64decode(user_data).decode().split("\n", 1)[1])
        cfg = json.loads(body["write_files"][0]["content"])
        assert builder == cfg["arm"].startswith(("build-", "patch-"))
        packages = {**cold.Cold.PACKAGES, **reuse.Reuse.PACKAGES} if "model_mib" in cfg else self.packages
        assert body.get("packages") == packages.get(cfg["arm"])
        assert all(self.v[v]["ro"] for v in volumes[1:]), "a layer clone was attached writable"
        self.builders += builder
        sid = self.new(self.s, "s", (key, cfg, volumes))
        self.peak = max(self.peak, len(self.s))
        return sid, "h", 1.0

    def attach(self, server, volume):
        cfg, content = self.s[server][1], self.v[volume]["content"]
        assert cfg["target"] == volume and cfg["target_gib"] == self.v[volume]["size"]
        if "model_mib" not in cfg:
            return
        arm = cfg["arm"]
        assert bool(content) == arm.startswith("patch")
        if arm in ("build-base", "build-golden", "patch-common"):
            content["numpy"] = cfg["numpy"].split("==")[1]
        if arm in ("build-variant", "build-golden", "patch-model"):
            content["model"] = {"bytes": 1, "sum": cfg["model_seed"], "matmul": 0}

    def console(self, sid):
        key, cfg, volumes = self.s[sid]
        row = {"nonce": cfg["nonce"], "arm": cfg["arm"], "ok": key not in self.bad, "error": "X", "phases": {}}
        if cfg["arm"].startswith("run-"):
            seen = {}
            for vid in volumes:
                seen.update(self.v[vid]["content"])
            row["proof"] = {"torch": "2.8.0+cpu", "numpy": seen["numpy"], **seen["model"]}
        elif cfg["arm"].startswith(("build-", "patch-")):
            row.update(blob="b", blob_bytes=1, tree="t")
            if cfg["arm"] in ("build-variant", "build-golden", "patch-model") and "model_mib" in cfg:
                row["expect"] = {"bytes": 1, "sum": cfg["model_seed"], "matmul": 0}
        else:
            row["proof"] = {
                "success": True,
                "framework_version": "2.8.0+cpu" if cfg["arm"] in ("layer", "golden") else "2.8.0+cu126",
                "tensor_device": "cpu",
                "iterations": 10,
                "checked_elements": 1024**2,
                "checksum": 2 * 1024**3,
                "max_abs_error": 0,
                "elapsed_seconds": 1,
            }
        self.adjust(key, cfg, row)
        packed = base64.b64encode(zlib.compress(json.dumps(row).encode())).decode()
        text = f"B1ATTACH {cfg['nonce']}\nB1RESULT {packed}"
        if sid not in self.partial:  # the first read catches the line half printed
            self.partial.add(sid)
            return text[:-21]
        return text

    def delete_server(self, sid):
        if self.s[sid][0] in self.immortal:
            raise TimeoutError("absence not verified")
        del self.s[sid]

    def owned_snapshots(self):
        return list(self.snap)

    def owned_images(self, key=None):
        return [i for i, name in self.img.items() if key in (None, name)]

    def delete_volume(self, vid):
        assert vid not in self.snap.values(), "a snapshot still depends on it"
        name = self.v[vid]["name"]
        self.tries[name] = self.tries.get(name, 0) + 1
        if self.tries[name] <= self.stuck.get(name, 0):
            raise TimeoutError("absence not verified")
        del self.v[vid]

    def _unused(self, ident):
        assert not any(v["parent"] == ident for v in self.v.values()), "a clone still depends on it"

    def delete_snapshot(self, sid):
        self._unused(sid)
        del self.snap[sid]

    def delete_image(self, iid, key):
        self._unused(iid)
        del self.img[iid]

    def owned_servers(self, key=None):
        return [i for i, row in self.s.items() if key is None or (row[0] + "-").startswith(key + "-")]

    def owned_volumes(self, key=None):
        return [i for i, row in self.v.items() if key is None or (row["name"] + "-").startswith(key + "-")]


def go(tmp_path, kind, specs, *, end=1e9, fake=None, **extra):
    t, fake = [0.0], fake or Fake()
    run = kind(fake, tmp_path, end=end, guest="", base_image="u", clock=lambda: t[0], monotonic=lambda: t[0],
               sleep=lambda s: t.__setitem__(0, t[0] + s), **extra)  # fmt: skip
    status = error = None
    try:
        status = run.run(specs)
    except cloud.Stop as stop:
        error = stop
    path = tmp_path / "ledger.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []
    return types.SimpleNamespace(fake=fake, run=run, status=status, error=error, rows=rows)


def events(outcome, name):
    return [r for r in outcome.rows if r["event"] == name]


# cold


def test_cold_completes_every_arm_and_leaves_nothing(tmp_path):
    out = go(tmp_path, cold.Cold, cold.plan(4, cold.ARMS), consumers=3)
    results = events(out, "arm_result")
    assert out.status == "complete" and len(results) == 20
    assert all(r["ok"] == 3 and "all_computed_s" in r for r in results)
    assert not (out.fake.s or out.fake.v or out.fake.snap or out.fake.img) and out.fake.builders == 16


def test_cold_keeps_what_a_failed_arm_built_and_skips_a_dead_arm(tmp_path):
    fake = Fake({f"c{r}-golden-build" for r in range(9)} | {"c0-layer-1"})
    out = go(tmp_path, cold.Cold, cold.plan(5, cold.ARMS), fake=fake, consumers=3)
    results = {r["id"]: r for r in events(out, "arm_result")}
    assert results["c0-layer"]["ok"] == 2 and "all_computed_s" not in results["c0-layer"]
    assert results["c1-layer"]["ok"] == 3 and len(events(out, "arm_skipped")) == 2 and not fake.s
    kept = {"-".join(v["name"].split("-")[:2]) for v in fake.v.values()}
    assert kept == {"c0-layer", "c0-golden", "c1-golden", "c2-golden"}


def test_cold_starts_no_arm_without_time_to_finish(tmp_path):
    assert go(tmp_path, cold.Cold, cold.plan(1, cold.ARMS), end=4000, consumers=1).status == "window_end"


def test_cold_resumes_in_the_original_order_and_survives_a_stuck_delete(tmp_path):
    assert cold.plan(10, cold.ARMS, 4) == cold.plan(10, cold.ARMS)[20:]
    fake = Fake(stuck={"c0-layer-0-boot": 99})
    out = go(tmp_path, cold.Cold, cold.plan(4, cold.ARMS), fake=fake, consumers=3)
    assert out.status == "complete" and len(events(out, "arm_result")) == 20
    assert [r["id"] for r in events(out, "leaked")] == ["c0-layer"]


@pytest.mark.parametrize("names", [cold.ARMS, reuse.ARMS])
def test_no_arm_name_could_claim_another_arms_resources(names):
    assert not [(a, b) for a in names for b in names if a != b and b.startswith(a + "-")]


def test_snapshot_golden_boots_clones_of_the_built_image(tmp_path):
    fake, seen = Fake(), {}
    volume, attach = fake.volume, fake.attach
    fake.volume = lambda name, size, **k: seen.setdefault(name, (size, k)) and volume(name, size, **k)
    built = []
    fake.attach = lambda server, vid: (
        built.append((fake.s[server][1]["arm"], fake.v[vid]["name"])),
        attach(server, vid),
    )
    out = go(tmp_path, cold.Cold, cold.plan(1, ("snapshot-golden",)), fake=fake, consumers=2)
    assert events(out, "arm_result")[0]["failed"] is None and not events(out, "uploaded")
    assert built == [("build-golden", "c0-snapshot-golden-target")]
    assert seen["c0-snapshot-golden-target"] == (20, {"image": "u"})
    (size, origin), other = seen["c0-snapshot-golden-0-boot"], seen["c0-snapshot-golden-1-boot"]
    assert (size, origin) == other and size == 20 and list(origin) == ["snapshot"]
    assert [r["parent"] for r in events(out, "clone")] == [{"image": origin["snapshot"]}] * 2
    assert not any("store" in name for name in seen) and not (fake.v or fake.snap or fake.s)


def test_cold_order_is_balanced():
    arms = ("layer", "snapshot-golden", "golden")
    orders = [tuple(cold.order(rep, arms)) for rep in range(10)]
    assert len(set(orders[:6])) == 6 and orders[6:] == orders[:4]
    for a in arms:
        assert all(sum(o.index(a) < o.index(b) for o in orders) == 5 for b in arms if b != a)


def write_run(directory, times, *, samples=(), arms=("layer", "golden"), **begin):
    """`times`: (rep, arm, built, ready, done); done None means failed, "cut" interrupted."""
    directory.mkdir()
    head = {"event": "begin", "mode": "cold", "inputs": {"arms": list(arms), "vms": 1}, "source_sha256": "s",
            **dict.fromkeys(report.SAME, "x"), **begin}  # fmt: skip
    rows, clock = [head], 0
    for rep, arm, built, ready, done in times:
        key = f"c{rep}-{arm}"
        rows.append({"event": "arm_start", "id": key, "rep": rep, "arm": arm, "time_ns": clock * 10**9})
        clock += 100
        good = isinstance(done, int)
        result = {"built_s": built, "artifact_ready_s": ready, "all_computed_s": done} if good else {}
        rows.append({"event": "arm_result", "id": key, "rep": rep, "arm": arm, "failed": None if good else "x",
                     "interrupted": done == "cut", "time_ns": clock * 10**9, **result})  # fmt: skip
    (directory / "ledger.jsonl").write_text("\n".join(map(json.dumps, rows)) + '\n{"half')
    (directory / "storage.jsonl").write_text("\n".join(map(json.dumps, samples)))
    return directory


def test_report_pairs_repetitions_and_marks_storage_problems(tmp_path):
    states = [
        ("active+clean+scrubbing", []),
        ("active+clean", []),
        ("active+clean", ["SLOW_OPS"]),
        ("active+clean", []),
    ]
    samples = [{"time": 50 + 100 * n, "checks": c, "pgs": {s: 9}} for n, (s, c) in enumerate(states)]
    done = [(0, "layer", 10, 12, 20), (0, "golden", 11, 50, 60), (1, "golden", 11, 51, 63), (1, "layer", 10, 13, 30)]
    run = write_run(tmp_path / "a", [*done, (2, "layer", 1, 1, None), (2, "golden", 11, 50, 61)], samples=samples)
    names, rows, notes = report.collect([run])
    assert names == ["layer", "golden"] and not notes
    assert [r["disturbed"] for r in rows] == [False, False, True, False, False, False]
    assert rows[1]["publish_s"] == 39 and rows[1]["deploy_s"] == 10
    everything, quiet = report.render([run]).split("Without the 1 arms")
    assert "| layer | 2/3 | 0/2 | 10.0 | 2.5 | 12.5 | 25.0 | 20.0 to 30.0 |" in everything
    assert "| layer - golden | 2 | -36.5 | -40.0 to -33.0 | 2/2 | 0.5000 |" in everything
    assert "| layer - golden | 1 | -40.0 | -40.0 to -40.0 | 1/1 | 1.0000 |" in quiet


@pytest.mark.parametrize(
    ("sample", "bad"),
    [
        ({"checks": [], "pgs": {"active+clean": 1}}, False),
        ({"checks": ["PG_NOT_DEEP_SCRUBBED"], "pgs": {"active+clean+scrubbing+deep": 1}}, False),
        ({"checks": ["OSD_DOWN"], "pgs": {"active+clean": 1}}, True),
        ({"checks": [], "pgs": {"active+undersized": 1}}, True),
        ({"checks": [], "pgs": {"active+clean+laggy": 1}}, True),
        ({"error": "ssh"}, True),
    ],
)
def test_what_counts_as_a_storage_problem(sample, bad):
    assert report.disturbed([{"time": 100, **sample}], 0, 200) == bad
    assert report.disturbed([{"time": 100, **sample}], 0, 300)  # two minutes without a sample


def test_report_replaces_only_repetitions_that_were_cut_off(tmp_path):
    whole = [(0, "layer", 1, 2, 20), (0, "golden", 1, 2, 60)]
    first = write_run(tmp_path / "a", [*whole, (1, "golden", 1, 2, 1), (1, "layer", 1, 2, "cut")])
    ended = write_run(tmp_path / "b", [*whole, (1, "golden", 1, 2, 1)])
    second = write_run(tmp_path / "c", [(1, "golden", 1, 2, 70), (1, "layer", 1, 2, None)], source_sha256="t")
    for run, results in ((first, 2), (ended, 1)):
        _, rows, notes = report.collect([run, second])
        assert [(r["rep"], r["arm"], r["all_computed_s"]) for r in rows][2:] == [(1, "golden", 70), (1, "layer", None)]
        assert notes == [f"Not used: repetition 1 of {run.name} was cut off after {results} arm results.",
                         "Note: c ran a different version of the runner."]  # fmt: skip
    with pytest.raises(SystemExit, match="complete in two runs"):
        report.collect([first, first])
    with pytest.raises(SystemExit, match="guest_sha256"):
        report.collect([first, write_run(tmp_path / "d", [], guest_sha256="y")])
    with pytest.raises(SystemExit, match="arms or number"):
        report.collect([first, write_run(tmp_path / "e", [], arms=("layer",))])
    with pytest.raises(SystemExit, match="is not a `cold` or `gpu` run"):
        report.collect([write_run(tmp_path / "f", [], mode="reuse")])


def test_report_names_real_failures_of_a_dropped_repetition(tmp_path):
    run = write_run(tmp_path / "a", [(0, "layer", 1, 2, None), (0, "golden", 1, 2, "cut")])
    _, rows, notes = report.collect([run])
    assert rows == [] and notes[1:] == ["It contained a real failure: layer, x"]


@pytest.mark.parametrize("own_failure", [False, True])
def test_only_a_stop_request_marks_an_arm_as_interrupted(tmp_path, own_failure):
    fake = Fake()
    run, _ = clocked(tmp_path, cold.Cold, fake, consumers=2)
    run.make = lambda *a: None
    consumed = []

    def consume(name, arm, art):
        consumed.append(name)
        if own_failure and name.endswith("-0"):
            raise RuntimeError("guest failed")
        fake.stopping = True
        raise cloud.Stop("interrupted")

    run.consume = consume
    run.one_arm({"rep": 0, "arm": "layer"})
    ledger = report.lines(tmp_path / "ledger.jsonl")
    (result,) = [r for r in ledger if r["event"] == "arm_result"]
    assert len(consumed) == 2 and result["failed"] and result["interrupted"] == (not own_failure)


def test_a_failed_identity_check_is_a_real_failure(tmp_path):
    fake = Fake()
    run, _ = clocked(tmp_path, cold.Cold, fake, consumers=1)

    def make(*args):
        fake.stopping = True
        raise cloud.Stop("volume binding")

    run.make = make
    run.one_arm({"rep": 0, "arm": "layer"})
    (result,) = [r for r in report.lines(tmp_path / "ledger.jsonl") if r["event"] == "arm_result"]
    assert result["interrupted"] is False


def test_a_renewed_approval_keeps_the_fingerprint():
    site = settings.parse({**SITE, "approved_until": "2030-01-01T00:00:00Z"})
    later = settings.parse({**SITE, "approved_until": "2031-01-01T00:00:00Z", "max_vms": 9, "lock_file": "/x"})
    other = settings.parse({**SITE, "approved_until": "2030-01-01T00:00:00Z", "volume_type_name": "other"})
    assert site.fingerprint() == later.fingerprint() != other.fingerprint()


def test_report_counts_skipped_arms_and_checks_every_clone(tmp_path):
    fake = Fake({f"c{r}-golden-build" for r in range(9)})
    out = go(tmp_path, cold.Cold, cold.plan(5, ("layer", "golden", "snapshot-golden")), fake=fake, consumers=2)
    head = {"event": "begin", "mode": "cold", "inputs": {"arms": ["layer", "golden", "snapshot-golden"], "vms": 2},
            "source_sha256": "s", **dict.fromkeys(report.SAME, "x")}  # fmt: skip
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("\n".join(json.dumps(r) for r in [head, *out.rows]))
    text = report.render([tmp_path])
    assert (
        "| golden | 0/5 | 0/0 |" in text
        and "| layer | 5/5 | 5/5 |" in text
        and "| snapshot-golden | 5/5 | 5/5 |" in text
    )
    wrong = [
        {**r, "parent": {"image": "other"}} if r["event"] == "clone" and "snapshot" in r["key"] else r for r in out.rows
    ]
    ledger.write_text("\n".join(json.dumps(r) for r in [head, *wrong]))
    assert "| snapshot-golden | 5/5 | 0/5 |" in report.render([tmp_path])


def test_sign_test():
    assert report.sign_test([-1] * 10) == pytest.approx(2 / 1024) == report.sign_test([1] * 10)
    assert report.sign_test([-1] * 9 + [1, 0]) == pytest.approx(22 / 1024) and report.sign_test([0]) == 1.0


# reuse


def test_reuse_deploys_the_right_content_and_leaves_nothing(tmp_path):
    out = go(tmp_path, reuse.Reuse, reuse.plan(3))
    assert out.status == "complete" and not (out.fake.s or out.fake.v or out.fake.snap)
    assert [r["failed"] for r in events(out, "arm_result")] == [None] * 9
    count = {(r["arm"], r["stage"]): len(r["builds"]) for r in events(out, "stage_result")}
    order = ("initial", "change_model", "change_common")
    assert [count["layer", s] for s in order] == [5, 1, 1]
    assert all([count[arm, s] for s in order] == [4, 1, 4] for arm in ("golden-fresh", "golden-patch"))
    assert len(events(out, "verified")) == 9 * 9


def test_reuse_counts_a_stuck_delete_as_a_leak(tmp_path):
    out = go(tmp_path, reuse.Reuse, reuse.plan(3), fake=Fake(stuck={"u0-layer-initial-run1-boot": 99}))
    assert out.status == "complete" and len(events(out, "arm_result")) == 9 and events(out, "leaked")


def test_reuse_keeps_the_volumes_of_a_failed_build_and_goes_on(tmp_path):
    out = go(tmp_path, reuse.Reuse, reuse.plan(3), fake=Fake({"u0-golden-patch-v2-0-build"}))
    assert [r["id"] for r in events(out, "arm_result") if r["failed"]] == ["u0-golden-patch"] and not out.fake.s
    assert {v["name"].split("-v")[0] for v in out.fake.v.values()} == {"u0-golden-patch"}


def test_reuse_order_of_december_stays_and_cells_are_balanced():
    assert [(s["rep"], s["arm"]) for s in reuse.plan(2)] == [
        (0, "layer"), (0, "golden-fresh"), (0, "golden-patch"), (1, "golden-fresh"), (1, "golden-patch"), (1, "layer"),
    ]  # fmt: skip
    arms, jobs = ("layer", "golden-patch"), (1, 4)
    whole = reuse.plan(8, 0, arms, jobs)
    assert reuse.plan(8, 5, arms, jobs) == [s for s in whole if s["rep"] >= 5]  # a resumed campaign keeps its order
    place = {}
    for rep in range(8):
        cells = [(s["arm"], s["jobs"]) for s in whole if s["rep"] == rep]
        assert len(set(cells)) == 4
        for n, a in enumerate(cells):
            for b in cells[n + 1 :]:
                place[a, b] = place.get((a, b), 0) + 1
    assert set(place.values()) == {4}  # each cell runs before each other one in half of the repetitions
    names = [reuse.unit(0, a, j) for a in reuse.ARMS for j in (1, 4)]
    assert not any(a != b and (a + "-").startswith(b + "-") for a in names for b in names)


class Meeting(Fake):
    """Builders of one wave wait for each other before they get their volume, which proves that they run together."""

    def __init__(self, wave, size, **k):
        super().__init__(**k)
        self.wave, self.barrier, self.started = wave, threading.Barrier(size), []

    def server(self, key, *a, **k):
        self.started.append(key)
        return super().server(key, *a, **k)

    def attach(self, server, volume):
        if any(name in self.s[server][0] for name in self.wave):
            self.barrier.wait(timeout=20)
        super().attach(server, volume)


def test_reuse_builds_run_together_and_wait_for_their_parent(tmp_path):
    fake = Meeting([f"golden-patch-v{i}-2-build" for i in range(4)], 4)
    out = go(tmp_path, reuse.Reuse, reuse.plan(1, 0, ("layer", "golden-patch"), (4,)), fake=fake)
    assert out.status == "complete" and not (fake.s or fake.v or fake.snap)
    assert [r["failed"] for r in events(out, "arm_result")] == [None] * 2
    assert {r["jobs"] for r in events(out, "stage_result")} == {4} and events(out, "builder")[0]["vcpus"] == 8
    initial = [key for key in fake.started if key.startswith("u0j4-golden-patch-v") and key.endswith("-0-build")]
    assert initial[0] == "u0j4-golden-patch-v0-0-build" and len(initial) == 4
    need = [n for n in fake.needs if n["builders"] == 4]
    assert len(need) == 3  # both first stages and the golden common change; a common change of the layer is one build
    assert fake.peak <= 4


def test_reuse_never_runs_more_builders_than_asked(tmp_path):
    out = go(tmp_path, reuse.Reuse, reuse.plan(1, 0, ("layer",), (2,)))
    assert out.status == "complete" and out.fake.needs[0]["builders"] == 2


@pytest.mark.parametrize("jobs", [1, 4])
def test_reuse_after_a_failed_build_no_vm_stays_and_no_later_build_starts(tmp_path, jobs):
    bad = f"{reuse.unit(0, 'golden-patch', jobs)}-v0-0-build"
    fake = Meeting([], 1, bad={bad})
    out = go(tmp_path, reuse.Reuse, reuse.plan(2, 0, ("golden-patch",), (jobs,)), fake=fake)
    assert [bool(r["failed"]) for r in events(out, "arm_result")] == [True, False] and not fake.s
    first = reuse.unit(0, "golden-patch", jobs) + "-"
    assert [key for key in fake.started if key.startswith(first)] == [bad]
    assert {v["name"] for v in fake.v.values()} == {bad, bad.replace("-build", "-art")}  # kept for diagnosis


def test_reuse_starts_no_waiting_build_after_a_failure(tmp_path):
    bad = {f"u0j2-golden-patch-v{i}-2-build" for i in (0, 1)}
    fake = Meeting(list(bad), 2, bad=bad)  # both run before either fails, whatever the thread timing
    go(tmp_path, reuse.Reuse, reuse.plan(1, 0, ("golden-patch",), (2,)), fake=fake)
    assert {key for key in fake.started if "-2-build" in key} == bad and not fake.s


def test_reuse_one_of_four_parallel_builds_fails(tmp_path):
    fake = Fake({"u0j4-golden-patch-v2-2-build"})
    out = go(tmp_path, reuse.Reuse, reuse.plan(2, 0, ("golden-patch",), (4,)), fake=fake)
    assert [r["id"] for r in events(out, "arm_result") if r["failed"]] == ["u0j4-golden-patch"] and not fake.s
    assert {v["name"].split("-v")[0] for v in fake.v.values()} == {"u0j4-golden-patch"}


@pytest.mark.parametrize(
    ("kind", "specs", "extra", "event", "times"),
    [
        (reuse.Reuse, reuse.plan(1), {}, "stage_result", ("ready_s",)),
        (cold.Cold, cold.plan(1, cold.ARMS), {"consumers": 1}, "arm_result", ("built_s", "artifact_ready_s")),
    ],
)
def test_a_slow_delete_of_a_builder_disk_is_not_measured(tmp_path, monkeypatch, kind, specs, extra, event, times):
    """Ceph took about 900 s for one of these on 2027-01-01; that time once counted as part of a build."""
    seen = []
    for slow in (0, 900):
        (tmp_path / str(slow)).mkdir()
        fake = Fake()
        run, t = clocked(tmp_path / str(slow), kind, fake, **extra)
        delete = fake.delete_volume

        def late(vid, delete=delete, fake=fake, t=t, slow=slow):
            t[0] += slow if fake.v[vid]["name"].endswith("-build") else 0
            delete(vid)

        fake.delete_volume = late
        assert run.run(specs) == "complete" and not fake.v
        rows = [json.loads(x) for x in (tmp_path / str(slow) / "ledger.jsonl").read_text().splitlines()]
        seen.append([[r.get(name) for name in times] for r in rows if r["event"] == event])
    assert seen[0] == seen[1] and seen[0]


def test_every_builder_gets_the_builder_flavor_when_threads_overlap(monkeypatch):
    c, gate, asked = cloud.Cloud(settings.parse(SITE), "m"), threading.Barrier(8), {}

    def create_server(name, flavor_id, block_device_mapping, **k):
        gate.wait(timeout=20)  # all eight requests are open at the same time
        asked[name] = flavor_id
        return types.SimpleNamespace(id="00000000-0000-0000-0000-00000000000a")

    def get_server(sid):
        return types.SimpleNamespace(
            status="ACTIVE", project_id=SITE["project_id"], attached_volumes=[{"id": "v"}], host_id="h"
        )

    conn = types.SimpleNamespace(
        current_project_id=SITE["project_id"],
        compute=types.SimpleNamespace(create_server=create_server, get_server=get_server),
    )
    monkeypatch.setattr(c, "connect", lambda: conn)
    monkeypatch.setattr(cloud, "_transient", lambda: (ConnectionError,))
    threads = [
        threading.Thread(target=c.server, args=(f"{i}", "", ["v"], 0), kwargs={"builder": i % 2 == 0}) for i in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    want = {f"m-{i}": SITE["consumer_flavor_id" if i % 2 else "builder_flavor_id"] for i in range(8)}
    assert asked == want


def test_reuse_command_line(capsys):
    ask = ["plan", "reuse", "--reps", "3", "--arms", "layer", "golden-patch", "--jobs", "1", "4", "--start", "2"]
    assert cli.main(ask) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["steps"] == 4 and shown["peak_vms"] == 4 and {s["rep"] for s in shown["order"]} == {2}
    assert cli.main(["plan", "reuse", "--reps", "1", "--jobs", "6"]) == 0
    assert json.loads(capsys.readouterr().out)["peak_vms"] == 6  # builders count against the approved VMs
    with pytest.raises(SystemExit, match="jobs names a value twice"):
        cli.main(["plan", "reuse", "--reps", "1", "--jobs", "4", "4"])


@pytest.mark.parametrize(
    ("state", "fine"),
    [("active+clean+scrubbing", True), ("active+clean+scrubbing+deep", True), ("active+undersized+degraded", False)],
)
def test_a_routine_scrub_does_not_block_a_campaign(monkeypatch, state, fine):
    c = cloud.Cloud(settings.parse(SITE), "m")
    status = {
        "health": {"status": "HEALTH_OK", "checks": {}},
        "pgmap": {"pgs_by_state": [{"state_name": "active+clean", "count": 9}, {"state_name": state, "count": 1}]},
        "osdmap": {"num_osds": 1, "num_up_osds": 1, "num_in_osds": 1},
    }
    monkeypatch.setattr(c, "ceph", lambda *a: status)
    if fine:
        assert c.health() == []
    else:
        with pytest.raises(RuntimeError, match="health changed"):
            c.health()


def test_the_interface_is_a_setting():
    assert settings.parse(SITE).interface == "public"
    assert settings.parse({**SITE, "interface": "internal"}).interface == "internal"
    with pytest.raises(ValueError, match="interface"):
        settings.parse({**SITE, "interface": "admin"})


# gpu


class GpuFake(Fake):
    packages = gpu.Gpu.PACKAGES

    def __init__(self, *a, change=None, **k):
        super().__init__(*a, **k)
        self.change, self.pins, self.order = change or {}, [], []

    def server(self, key, *a, **k):
        self.order.append(key)
        out = super().server(key, *a, **k)
        cfg = self.s[out[0]][1]
        if "wheel" in cfg:
            self.pins.append(cfg["pins"])
        return out

    def adjust(self, key, cfg, row):
        if cfg["arm"] == "probe-gpu":
            row["driver"] = "GPU, 535"
        if "wheel" in cfg:
            row["packages"] = ["numpy==2.2.6", "sympy==1.14", "torch==2.8.0+cu126"]
        if "proof" in row:
            row["proof"].update(
                framework_version="2.8.0+cu126", tensor_device="cuda:0", cuda_available=True, device_count=1,
                cuda_runtime="12.6", cuda_allocated_bytes=4096, device_name="GPU", nvidia_smi={"driver": "535"},
            )  # fmt: skip
        for where, values in self.change.get(key, {}).items():
            (row if where == "row" else row[where]).update(values)


def test_gpu_measures_every_arm_with_one_vm_at_a_time_and_leaves_nothing(tmp_path):
    fake = GpuFake()
    out = go(tmp_path, gpu.Gpu, cold.plan(3, gpu.ARMS), fake=fake)
    assert out.status == "complete" and not (fake.s or fake.v or fake.snap or fake.img) and fake.peak == 1
    assert fake.order[0] == "probe" and events(out, "gpu_probe")[0]["driver"] == "GPU, 535"
    done = [(r["rep"], r["arm"]) for r in events(out, "arm_result") if r["failed"] is None]
    assert done == [(s["rep"], s["arm"]) for s in cold.plan(3, gpu.ARMS)] and len(done) == 9
    assert all(r["gpu"] == "GPU" for r in events(out, "consumer_valid"))
    assert fake.pins[0] == [] and all(p == ["numpy==2.2.6", "sympy==1.14", "torch==2.8.0+cu126"] for p in fake.pins[1:])


def test_gpu_layer_and_golden_use_clones_and_direct_uses_the_plain_image(tmp_path):
    out = go(tmp_path, gpu.Gpu, cold.plan(1, gpu.ARMS), fake=GpuFake())
    published, parents = {r["id"]: r["snapshot"] for r in events(out, "published")}, {}
    for row in events(out, "clone"):
        parents.setdefault(row["key"], []).append(row["volume"])
    assert set(published) == {"c0-layer", "c0-snapshot-golden", "c0-direct"} and published["c0-direct"] is None
    assert published["c0-layer"] and published["c0-snapshot-golden"]
    assert [len(parents[f"c0-{a}-0"]) for a in gpu.ARMS] == [2, 1, 1]


def test_gpu_boot_disks_come_from_the_right_source(tmp_path):
    fake, seen = GpuFake(), {}
    make = fake.volume

    def volume(name, size, image=None, snapshot=None):
        seen[name] = (size, image, bool(snapshot))
        return make(name, size, image=image, snapshot=snapshot)

    fake.volume = volume
    go(tmp_path, gpu.Gpu, cold.plan(1, gpu.ARMS), fake=fake)
    assert seen["c0-layer-0-boot"] == seen["c0-direct-0-boot"] == (40, "u", False)
    assert seen["c0-snapshot-golden-0-boot"] == (40, None, True) and seen["c0-layer-0-store"][2]


@pytest.mark.parametrize(
    "wrong",
    [
        {"tensor_device": "cpu"},
        {"framework_version": "2.8.0+cpu"},
        {"cuda_available": False},
        {"cuda_allocated_bytes": 0},
        {"device_count": 2},
        {"cuda_runtime": "12.8"},
        {"max_abs_error": 1},
    ],
)
def test_gpu_refuses_anything_but_the_right_computation_on_the_gpu(tmp_path, wrong):
    fake = GpuFake(change={"c0-direct-0": {"proof": wrong}})
    out = go(tmp_path, gpu.Gpu, cold.plan(1, gpu.ARMS), fake=fake)
    assert [r["id"] for r in events(out, "arm_result") if r["failed"]] == ["c0-direct"] and not fake.s
    assert "workload mismatch" in events(out, "consumer_failed")[0]["error"]


def test_gpu_stops_before_measuring_without_a_driver(tmp_path):
    fake = GpuFake({"probe"})
    out = go(tmp_path, gpu.Gpu, cold.plan(1, gpu.ARMS), fake=fake)
    assert "no working GPU driver" in str(out.error) and fake.order == ["probe"] and not events(out, "arm_start")
    out.run.sweep()
    assert not fake.s


def test_gpu_arms_must_install_the_same_versions(tmp_path):
    fake = GpuFake(change={"c0-direct-0": {"row": {"packages": ["numpy==2.2.6", "sympy==1.15"]}}})
    out = go(tmp_path, gpu.Gpu, cold.plan(1, gpu.ARMS), fake=fake)
    assert [r["id"] for r in events(out, "arm_result") if r["failed"]] == ["c0-direct"]


def test_gpu_report_has_the_three_arms(tmp_path):
    (tmp_path / "run").mkdir()
    go(tmp_path / "run", gpu.Gpu, cold.plan(2, gpu.ARMS), fake=GpuFake())
    path = tmp_path / "run/ledger.jsonl"
    head = {"event": "begin", "mode": "gpu", "inputs": {"arms": list(gpu.ARMS)}, **dict.fromkeys(report.SAME, "x")}
    path.write_text(json.dumps({**head, "source_sha256": "s"}) + "\n" + path.read_text())
    text = report.render([tmp_path / "run"])
    assert all(f"| {arm} | 2/2 |" in text for arm in gpu.ARMS) and "| layer - direct | 2 |" in text


def guest_module(monkeypatch, tmp_path, cfg):
    """The guest script with its console, files and commands replaced."""
    module = types.ModuleType("guest")
    source = (PACKAGE / "cold_guest.py").read_text()
    source = source.replace("/opt/b1-input.json", str(tmp_path / "in.json"))
    source = source.replace("/opt/b1-constraints.txt", str(tmp_path / "pins.txt"))
    (tmp_path / "in.json").write_text(json.dumps({"nonce": "n", **cfg}))
    exec(compile(source, "cold_guest.py", "exec"), module.__dict__)
    calls, lines = [], []

    def cmd(*args, timeout=600):
        calls.append(args)
        if args[0] == "nvidia-smi":
            raise FileNotFoundError("nvidia-smi")
        return json.dumps({"palimpsest_workload": {"success": True}}) if args[0] == "runuser" else ""

    monkeypatch.setattr(module, "cmd", cmd, raising=False)
    monkeypatch.setattr(module, "console", lines.append, raising=False)
    monkeypatch.setattr(module.time, "sleep", lambda s: None)
    return module, calls, lambda: json.loads(zlib.decompress(base64.b64decode(lines[-1].split()[1])))


def test_the_guest_installs_directly_with_pinned_versions_and_hashes_nothing(monkeypatch, tmp_path):
    cfg = {"arm": "direct", "wheel": "W", "argv": ["python3"], "pins": ["sympy==1.14", "torch==2.8.0+cu126"]}
    module, calls, result = guest_module(monkeypatch, tmp_path, cfg)
    monkeypatch.setattr(module, "describe", lambda: pytest.fail("hashing would count as installation time"))
    module.main()
    assert result()["ok"] and {"pip_install", "process"} <= set(result()["phases"])
    assert (tmp_path / "pins.txt").read_text() == "sympy==1.14\n"  # torch comes from the hashed wheel
    assert any("--constraint" in call for call in calls) and calls[-1][0] == "runuser"


def test_the_guest_reports_a_missing_driver(monkeypatch, tmp_path):
    module, _, result = guest_module(monkeypatch, tmp_path, {"arm": "probe-gpu"})
    module.main()
    assert result()["ok"] is False and result()["error"] == "FileNotFoundError"


def test_gpu_settings_and_command_line(capsys):
    with pytest.raises(ValueError, match="gpu_base_image_id"):
        settings.parse(SITE).for_gpu()
    ids = {"gpu_base_image_id": SITE["base_image_id"][:-1] + "a", "gpu_flavor_id": SITE["base_image_id"][:-1] + "b"}
    site = settings.parse({**SITE, **ids}).for_gpu()
    assert (site.base_image_id, site.consumer_flavor_id) == tuple(ids.values())
    assert site.builder_flavor_id == SITE["builder_flavor_id"]
    assert cli.main(["plan", "gpu", "--reps", "10"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["peak_vms"] == 1 and shown["steps"] == 30
    for mode, scenario in (("gpu", b"scenario='torch-cuda'"), ("cold", b"scenario='torch-cpu'")):
        packed = re.search(r"b64decode\('([^']+)'", cli.workload(mode)[2])[1]
        assert zlib.decompress(base64.b64decode(packed)).startswith(scenario)


# rounds

PREPARED = {"image": "g", "snapshot": "S", "store": "T", "blob": "b", "blob_bytes": 1}


def deploy(tmp_path, n, sizes, fake=None):
    return go(tmp_path, rounds.Rounds, rounds.plan(n, sizes), fake=fake, prepared=PREPARED)


def test_rounds_records_a_failed_vm_and_continues(tmp_path):
    out = deploy(tmp_path, 2, [1, 4], Fake({"r0-l4-2"}))
    results = {r["id"]: r for r in events(out, "batch_result")}
    assert out.status == "complete" and len(results) == 8 and sum(r["failed"] for r in results.values()) == 1
    assert results["r0-l4"]["wall_s"] is None and not out.fake.s
    assert set(out.fake.v) == out.run.keep and len(out.run.keep) == 2
    assert len(list(tmp_path.glob("console-r0-l4-2-*.txt"))) == 1


def test_rounds_stops_after_dead_batches(tmp_path):
    out = deploy(tmp_path, 9, [1], Fake({f"r{r}-{p}1-0" for r in range(9) for p in "gl"}))
    assert out.error and len(events(out, "batch_result")) == 3


def test_rounds_defers_a_slow_delete_and_does_without_lost_lineage(tmp_path, monkeypatch):
    def lost(self, vid):
        raise TimeoutError("ssh")

    monkeypatch.setattr(Fake, "parent", lost)
    out = deploy(tmp_path, 1, [1, 4], Fake(stuck={"r0-g4-1-boot": 4, "r0-g1-0-boot": 1}))
    assert out.status == "complete" and len(events(out, "batch_result")) == 4
    assert [r["key"] for r in events(out, "release_deferred")] == ["r0-g4-1"]
    assert all("unverified" in r["parent"] for r in events(out, "clone"))
    assert not out.fake.s and not out.fake.v  # the final cleanup removed the deferred volume


@pytest.mark.parametrize("stop", [False, True])
def test_rounds_releases_its_vms_soon_when_ceph_is_out_of_reach(tmp_path, monkeypatch, stop):
    fake, looked, deleted = Fake(), [], []
    run, t = clocked(tmp_path, rounds.Rounds, fake, prepared=PREPARED)
    delete = Fake.delete_server

    def lost(self, vid):
        looked.append(t[0])
        self.stopping = stop
        t[0] += 45
        raise TimeoutError("ssh")

    def timed(self, sid):
        deleted.append(t[0])
        delete(self, sid)

    monkeypatch.setattr(Fake, "parent", lost)
    monkeypatch.setattr(Fake, "delete_server", timed)
    run.one({"round": 0, "path": "layer", "c": 20})
    assert deleted[0] - looked[0] <= (45 if stop else 225) and not fake.s


def test_prepare_keeps_its_result_when_the_last_listing_fails(tmp_path, monkeypatch):
    run, _ = clocked(tmp_path, cold.Cold, Fake(), consumers=0)
    monkeypatch.setattr(Fake, "owned_images", lambda self, key=None: 1 / 0)
    assert cli.prepare(run)["image"] in run.cloud.img


def test_rounds_stops_on_an_ownership_mismatch(tmp_path, monkeypatch):
    def refuse(self, sid):
        raise cloud.Stop("server ownership")

    monkeypatch.setattr(Fake, "delete_server", refuse)
    assert "ownership" in str(deploy(tmp_path, 1, [1]).error)


def test_rounds_pairs_are_adjacent_and_alternate():
    sizes = [1, 2, 4, 10, 20]
    firsts = []
    for r in range(10):
        b = rounds.round_batches(r, sizes)
        assert all(b[i]["c"] == b[i + 1]["c"] and b[i]["path"] != b[i + 1]["path"] for i in range(0, 10, 2))
        firsts.append(tuple(x["path"] for x in b[::2]))
    assert set(firsts) == set(firsts[:2]) and firsts[0] != firsts[1]
    resumed = rounds.plan(7, sizes, 5, 3)
    assert resumed == rounds.round_batches(5, sizes)[6:] + rounds.round_batches(6, sizes)


def test_prepare_keeps_exactly_what_rounds_deploys(tmp_path):
    fake = Fake()
    run = cold.Cold(fake, tmp_path, end=1e9, guest="", base_image="u", consumers=0, clock=lambda: 0.0,
                    sleep=lambda s: None)  # fmt: skip
    art = cli.prepare(run)
    assert set(PREPARED) <= set(art) and not fake.s
    assert set(fake.v) == {art["store"], art["golden_volume"]} and fake.snap == {art["snapshot"]: art["store"]}
    assert fake.v[art["store"]]["ro"] and set(fake.img) == {art["image"]}


# admission


@pytest.mark.parametrize(
    ("kind", "specs", "extra"),
    [
        (cold.Cold, cold.plan(1, cold.ARMS), {"consumers": 3}),
        (gpu.Gpu, cold.plan(1, gpu.ARMS), {}),
        (reuse.Reuse, reuse.plan(1), {}),
        (reuse.Reuse, reuse.plan(1, jobs=(4,)), {}),
        (rounds.Rounds, rounds.plan(1, [1, 4]), {"prepared": PREPARED}),
    ],
)
def test_admission_covers_everything_a_step_creates(tmp_path, monkeypatch, kind, specs, extra):
    """The peak of volumes, GiB, snapshots and VMs after an admission never exceeds what was asked for."""
    fake = GpuFake() if kind is gpu.Gpu else Fake()
    base, peak = {}, {}

    def usage():
        gib = sum(v["size"] for v in fake.v.values()) + sum(fake.v[v]["size"] for v in fake.snap.values())
        return {"volumes": len(fake.v), "gib": gib, "snapshots": len(fake.snap), "vms": len(fake.s)}

    def check():
        need = {**fake.needs[-1], "vms": fake.needs[-1]["builders"] + fake.needs[-1]["consumers"]}
        with fake.lock:
            for name, value in usage().items():
                peak[name] = value - base[name]
                assert peak[name] <= need[name], (name, peak[name], need)

    admit = Fake.preflight

    def preflight(self, **need):
        base.update(usage())
        return admit(self, **need)

    monkeypatch.setattr(Fake, "preflight", preflight)
    for name in ("volume", "snapshot", "server"):
        original = getattr(Fake, name)

        def checked(self, *a, _original=original, **k):
            made = _original(self, *a, **k)
            check()
            return made

        monkeypatch.setattr(Fake, name, checked)
    out = go(tmp_path, kind, specs, fake=fake, **extra)
    assert out.status == "complete" and not events(out, "consumer_failed")
    assert all(r["failed"] is None for r in events(out, "arm_result"))


def quota(usage, **limits):
    class Quota(dict):
        pass

    q = Quota(limits)
    q.usage = usage
    return q


def sdk(monkeypatch, compute, storage):
    c = cloud.Cloud(settings.parse(SITE), "m")
    flavors = {SITE["builder_flavor_id"]: (8, 16384), SITE["consumer_flavor_id"]: (1, 2048)}
    c.local.conn = types.SimpleNamespace(
        current_project_id=SITE["project_id"],
        compute=types.SimpleNamespace(
            get_quota_set=lambda *a, **k: compute,
            get_flavor=lambda i: types.SimpleNamespace(vcpus=flavors[i][0], ram=flavors[i][1]),
        ),
        block_storage=types.SimpleNamespace(get_quota_set=lambda *a, **k: storage),
    )
    monkeypatch.setattr(c, "wait_health", lambda: [])
    return c


@pytest.mark.parametrize("short", [None, "instances", "cores", "ram", "volumes", "gigabytes", "snapshots"])
def test_preflight_reads_every_quota_from_the_real_flavors(monkeypatch, short):
    need = {"instances": 5, "cores": 12, "ram": 24576, "volumes": 10, "gigabytes": 192, "snapshots": 1}
    limits = {k: v + 1 - (k == short) for k, v in need.items()}
    used = dict.fromkeys(need, 1)
    c = sdk(monkeypatch, quota(used, **limits), quota(used, **limits))
    ask = {"builders": 1, "consumers": 4, "volumes": 10, "gib": 192, "snapshots": 1}
    if short:
        with pytest.raises(cloud.Stop, match=short):
            c.preflight(**ask)
    else:
        assert c.preflight(**ask) == {"ceph_warnings": []}


# disk counters


def reading(read, boot_id="b", roles=("boot", "layer"), **change):
    one = {"read_bytes": read, "write_bytes": 10, "read_ios": 1, "write_ios": 1, "io_ms": 5, **change}
    return {"boot_id": boot_id, "disks": {role: dict(one) for role in roles}}


def test_disk_usage_covers_the_boot_and_the_computation():
    io, why = diskio.usage({"before": reading(100), "after": reading(130)}, ("boot", "layer"))
    assert (
        why is None and io["boot"]["until_compute"]["read_bytes"] == 100 and io["layer"]["compute"]["read_bytes"] == 30
    )
    assert diskio.total(io, "read_bytes") == 260 and diskio.total(io, "read_bytes", "layer") == 130


@pytest.mark.parametrize(
    ("report_", "why"),
    [
        ({"before": reading(100), "after": reading(3, boot_id="c")}, "rebooted"),
        ({"before": reading(100), "after": reading(3)}, "went backwards"),
        ({"before": reading(1), "after": reading(2, roles=("boot",))}, "no counters for the layer disk"),
        ({"before": reading(1, roles=()), "after": reading(2)}, "no counters for the boot disk"),
        ({"before": reading(1), "after": reading(2, io_ms=None)}, "damaged"),
        ({"before": reading(1)}, "no counters"),
        ({"error": "OSError: x"}, "OSError"),
        (None, "no counters"),
    ],
)
def test_unusable_disk_counters_are_named_and_never_used(report_, why):
    io, found = diskio.usage(report_, ("boot", "layer"))
    assert io is None and why in found


class IoFake(Fake):
    lost = ()

    def adjust(self, key, cfg, row):
        if "disks" in cfg and key not in self.lost:
            layer = len(cfg["disks"]) == 2
            row["io"] = {
                "before": reading(100 if layer else 400, roles=cfg["disks"]),
                "after": reading(150 if layer else 500, roles=cfg["disks"]),
            }


def io_run(path, fake, specs):
    path.mkdir()
    out = go(path, rounds.Rounds, specs, fake=fake, prepared=PREPARED)
    ledger = path / "ledger.jsonl"
    ledger.write_text(json.dumps({"event": "begin", "mode": "rounds"}) + "\n" + ledger.read_text())
    return out


def test_io_tables_have_sums_per_batch_and_medians_per_vm(tmp_path, capsys):
    fake = IoFake()
    fake.lost = {"r0-l4-2"}
    out = io_run(tmp_path / "a", fake, rounds.plan(1, [2, 4]))
    assert out.status == "complete" and sum(r["failed"] for r in events(out, "batch_result")) == 0
    assert cli.main(["io", str(tmp_path / "a"), "--output", str(tmp_path / "csv")]) == 0
    assert json.loads(capsys.readouterr().out) == {"batches": 4, "vms": 12, "vms_without_counters": 1}
    with (tmp_path / "csv/batches.csv").open() as stream:
        rows = {(r["path"], r["vms"]): r for r in csv.DictReader(stream)}
    assert rows["golden", "4"]["sum_all_read_bytes"] == "2000" and rows["golden", "4"]["sum_layer_read_bytes"] == ""
    assert rows["layer", "2"]["sum_all_read_bytes"] == "600" and rows["layer", "2"]["sum_layer_read_bytes"] == "300"
    assert float(rows["layer", "2"]["median_all_read_bytes"]) == 300
    short = rows["layer", "4"]  # one VM without counters: no sum that would look like less I/O
    assert short["vms_with_io"] == "3" and short["sum_all_read_bytes"] == "" and short["wall_s"]
    with (tmp_path / "csv/vms.csv").open() as stream:
        vms = {r["vm"]: r for r in csv.DictReader(stream)}
    assert "no counters" in vms["r0-l4-2"]["io_error"] and vms["r0-l4-1"]["layer_compute_read_bytes"] == "50"


def test_io_tables_refuse_other_runs_and_repeated_batches(tmp_path):
    io_run(tmp_path / "a", IoFake(), rounds.plan(1, [1]))
    io_run(tmp_path / "b", IoFake(), rounds.plan(1, [1]))
    with pytest.raises(SystemExit, match="in two runs"):
        diskio.collect([tmp_path / "a", tmp_path / "b"])
    (tmp_path / "b/ledger.jsonl").write_text('{"event": "begin", "mode": "cold"}\n')
    with pytest.raises(SystemExit, match="not a `rounds` run"):
        diskio.collect([tmp_path / "b"])


def test_the_guest_finds_each_disk_by_its_volume_id(monkeypatch, tmp_path):
    boot, layer = "11111111-2222-3333-4444-555555555555", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    cfg = {"arm": "golden", "argv": ["python3"], "disks": {"boot": boot, "layer": layer}}
    module, _, result = guest_module(monkeypatch, tmp_path, cfg)
    ask, stats, now = module.cmd, tmp_path / "diskstats", [0]
    (tmp_path / "boot_id").write_text("b\n")

    def cmd(*args, timeout=600):
        if args[0] == "lsblk":
            now[0] += 1  # the disk names are not in the order of the volumes
            disks = [(n, s, now[0]) for n, s in (("vda", layer[:20]), ("vdb", boot[:20]), ("vdc", "other"))]
            stats.write_text(
                "".join(f"1 0 {n} 7 0 {8 * k if n == 'vdb' else 2 * k} 0 1 0 4 0 0 9 9\n" for n, _, k in disks)
            )
            return json.dumps({"blockdevices": [{"name": n, "serial": s} for n, s, _ in disks]})
        return ask(*args, timeout=timeout)

    monkeypatch.setattr(module, "cmd", cmd)
    places = {"/proc/diskstats": stats, "/proc/sys/kernel/random/boot_id": tmp_path / "boot_id"}
    monkeypatch.setattr(module, "Path", lambda p: places.get(p, Path(p)))
    module.main()
    io, why = diskio.usage(result()["io"], ("boot", "layer"))
    assert why is None and result()["ok"]
    assert io["boot"]["until_compute"]["read_bytes"] == 8 * 512 and io["layer"]["compute"]["read_bytes"] == 2 * 512


def test_a_guest_that_cannot_read_counters_still_reports_its_computation(monkeypatch, tmp_path):
    cfg = {"arm": "golden", "argv": ["python3"], "disks": {"boot": "x"}}
    module, _, result = guest_module(monkeypatch, tmp_path, cfg)
    module.main()  # lsblk gives nothing here
    assert result()["ok"] and "error" in result()["io"]


def test_the_artifact_format_changes_with_the_code_that_builds_artifacts():
    """Measuring code may change freely. If this fails, decide whether old artifacts still fit, then update both."""
    source = (PACKAGE / "cold_guest.py").read_text()
    names = ("install", "pack", "build_golden", "fetch_docker_layers", "golden_root")
    tree = {n.name: ast.get_source_segment(source, n) for n in ast.parse(source).body if isinstance(n, ast.FunctionDef)}
    found = hashlib.sha256("\n".join(tree[n] for n in names).encode()).hexdigest()
    assert (cold.ARTIFACT_FORMAT, found[:16]) == (1, "5517516212e67bae")


# a pause between repetitions


@pytest.mark.parametrize(
    ("kind", "specs", "extra", "at"),
    [
        (cold.Cold, cold.plan(2, cold.ARMS), {"consumers": 4}, {"next_rep": 1}),
        (reuse.Reuse, reuse.plan(2), {}, {"next_rep": 1}),
        (rounds.Rounds, rounds.plan(2, [4]), {"prepared": PREPARED}, {"next_round": 1}),
    ],
)
def test_a_pause_waits_for_the_next_repetition_and_is_not_a_failure(tmp_path, kind, specs, extra, at):
    flag, t, waited = tmp_path / "PAUSE", [0.0], []
    plain = tmp_path / "plain"
    plain.mkdir()
    expected = go(plain, kind, specs, **extra)
    results = ("arm_result", "batch_result")

    def sleep(seconds):
        t[0] += seconds
        last = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
        if last["event"] == "paused":
            waited.append(dict(vms=len(fake.s)))
            if len(waited) == 100:
                flag.unlink()

    fake = Fake()
    run = kind(
        fake,
        tmp_path,
        end=1e9,
        guest="",
        base_image="u",
        clock=lambda: t[0],
        monotonic=lambda: t[0],
        sleep=sleep,
        **extra,
    )
    record = run.rec

    def rec(event, **fields):
        record(event, **fields)
        if event in results and not waited:
            flag.touch()  # asked for in the middle of the first repetition

    run.rec = rec
    assert run.run(specs) == "complete"
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    (paused,), (resumed,) = ([r for r in rows if r["event"] == e] for e in ("paused", "resumed"))
    assert at.items() <= paused.items() and at.items() <= resumed.items() and resumed["released"]
    assert resumed["seconds"] >= 490 and {w["vms"] for w in waited} == {0}
    now = [(r["id"], r["failed"]) for r in rows if r["event"] in results]
    assert now == [(r["id"], r["failed"]) for r in expected.rows if r["event"] in results]


def test_a_pause_ends_with_the_approved_time(tmp_path):
    (tmp_path / "PAUSE").touch()
    out = go(tmp_path, cold.Cold, cold.plan(1, cold.ARMS), end=20000, consumers=4)
    assert out.status == "window_end" and not events(out, "arm_start") and not events(out, "resumed")[0]["released"]


# cleanup, interrupts and the approved time


def clocked(tmp_path, kind, fake, *, end=1e9, **extra):
    t = [0.0]
    run = kind(fake, tmp_path, end=end, guest="", base_image="u", clock=lambda: t[0], monotonic=lambda: t[0],
               sleep=lambda s: t.__setitem__(0, t[0] + s), **extra)  # fmt: skip
    return run, t


@pytest.mark.parametrize(
    ("kind", "specs", "extra", "vm"),
    [
        (cold.Cold, cold.plan(2, cold.ARMS), {"consumers": 4}, "c0-layer-1"),
        (reuse.Reuse, reuse.plan(2), {}, "u0-layer-initial-run1"),
        (rounds.Rounds, rounds.plan(2, [4]), {"prepared": PREPARED}, "r0-g4-1"),
    ],
)
def test_a_vm_that_cannot_be_deleted_ends_the_campaign_but_not_the_cleanup(tmp_path, kind, specs, extra, vm):
    fake = Fake()
    fake.immortal = {vm}
    out = go(tmp_path, kind, specs, fake=fake, **extra)
    assert "could not be deleted" in str(out.error) and fake.peak <= 4
    assert [row[0] for row in fake.s.values()] == [vm]
    assert out.run.sweep() == list(fake.s) and out.run.drain()
    fake.immortal = set()
    assert out.run.sweep() == [] and not fake.s


def test_the_sweep_outlasts_an_api_outage_and_names_what_remains(tmp_path, monkeypatch):
    fake = Fake()
    run, _ = clocked(tmp_path, cold.Cold, fake, consumers=0)
    art = cli.prepare(run)
    fake.s = {"a": ("a", {}, []), "b": ("b", {}, [])}
    calls = []

    def flaky(self, key=None):
        calls.append(1)
        if len(calls) < 6:
            raise ConnectionError("api down")
        return list(self.s)

    monkeypatch.setattr(Fake, "owned_servers", flaky)
    assert run.sweep() == [] and not fake.s
    last = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert last["event"] == "remaining" and last["servers"] == [] and last["images"] == [art["image"]]
    assert last["snapshots"] == [art["snapshot"]] and set(last["volumes"]) == {art["store"], art["golden_volume"]}
    monkeypatch.setattr(Fake, "owned_servers", lambda self, key=None: 1 / 0)
    assert run.sweep() == ["unknown"]


@pytest.mark.parametrize(
    ("kind", "specs", "extra"),
    [
        (cold.Cold, cold.plan(1, cold.ARMS), {"consumers": 2}),
        (reuse.Reuse, reuse.plan(1), {}),
        (rounds.Rounds, rounds.plan(1, [1]), {"prepared": PREPARED}),
    ],
)
@pytest.mark.parametrize("refusals", [3, 99])
def test_nothing_is_created_when_the_wait_for_quota_used_up_the_time(
    tmp_path, monkeypatch, kind, specs, extra, refusals
):
    tries = []

    def busy(self, **need):
        tries.append(1)
        if len(tries) <= refusals:
            raise cloud.Stop("quota not available")
        return {}

    monkeypatch.setattr(Fake, "preflight", busy)
    monkeypatch.setattr(campaign, "ADMIT_WAIT_S", 3000)
    out = go(tmp_path, kind, specs, end=11000, **extra)
    assert out.status == "window_end" and not out.fake.n and events(out, "window_end")


def test_a_slow_health_probe_counts_against_the_time(tmp_path, monkeypatch):
    fake = Fake()
    run, t = clocked(tmp_path, cold.Cold, fake, end=10000, consumers=1)
    monkeypatch.setattr(fake, "preflight", lambda **need: t.__setitem__(0, 9000))
    with pytest.raises(cloud.WindowEnd):
        run.admit()
    with pytest.raises(TimeoutError):
        run.create("volume", "x", 1)
    assert not fake.n


def outcome_of(tmp_path, run, specs=None):
    args = types.SimpleNamespace(output=tmp_path)
    site = types.SimpleNamespace(base_image_id="u")
    run.run = specs if callable(specs) else run.run
    try:
        with cli.stop_signals(run.cloud):
            cli.finish(run, "cold", args, site, {"guest_sha256": "g"})
    except BaseException as error:
        return error, json.loads((tmp_path / "state.json").read_text())
    return None, json.loads((tmp_path / "state.json").read_text())


def test_repeated_signals_leave_no_vm(tmp_path, monkeypatch):
    """Workers still create resources when the signals arrive; none may outlive the command."""
    fake = Fake()
    run = cold.Cold(fake, tmp_path, end=time.time() + 1e6, guest="", base_image="u", consumers=4,
                    sleep=lambda s: time.sleep(0.01))  # fmt: skip
    create = Fake.server

    def slow(self, *a, **k):
        if a[0].endswith("-0"):  # all signals arrive before this worker's VM exists
            for number in (signal.SIGTERM, signal.SIGINT, signal.SIGTERM):
                signal.pthread_kill(threading.main_thread().ident, number)
                time.sleep(0.05)
        return create(self, *a, **k)

    monkeypatch.setattr(Fake, "server", slow)
    monkeypatch.setattr(Fake, "console", lambda self, sid: "")

    def body(specs):
        run.deploy("c0-golden", "golden", {"image": "g"}, 4)

    monkeypatch.setattr(cli, "specs_of", lambda args: [])
    error, state = outcome_of(tmp_path, run, body)
    assert "interrupted" in str(error) and not fake.s
    assert fake.peak
    assert state["status"] == "interrupted" and state["servers"] == []


def test_a_signal_during_a_builder_create_lets_the_call_finish(tmp_path, monkeypatch):
    fake = Fake()
    run, _ = clocked(tmp_path, cold.Cold, fake, consumers=1)
    create = Fake.server

    def interrupted(self, *a, **k):
        signal.raise_signal(signal.SIGTERM)  # a shell's background jobs ignore SIGINT
        return create(self, *a, **k)

    monkeypatch.setattr(Fake, "server", interrupted)
    specs = cold.plan(2, cold.ARMS)
    monkeypatch.setattr(cli, "specs_of", lambda args: specs)
    error, state = outcome_of(tmp_path, run)
    assert "interrupted" in str(error) and state["servers"] == [] and not fake.s and fake.builders == 1


def test_a_create_that_nova_finishes_late_is_still_swept(tmp_path, monkeypatch):
    fake = Fake()
    run, t = clocked(tmp_path, cold.Cold, fake, consumers=1)

    def sleep(seconds):
        t[0] += seconds
        if not fake.n:
            fake.new(fake.s, "s", ("late", {}, []))

    run.sleep = sleep
    assert run.sweep() == [] and fake.n == 1 and not fake.s


def test_a_stop_request_survives_a_closed_terminal(monkeypatch):
    def gone(fd, data):
        raise OSError("closed")

    site = types.SimpleNamespace(stopping=False)
    with cli.stop_signals(site):
        monkeypatch.setattr(cli.os, "write", gone)
        signal.raise_signal(signal.SIGTERM)
        assert site.stopping


def test_nohup_keeps_protecting_a_run():
    before = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        site = types.SimpleNamespace(stopping=False)
        with cli.stop_signals(site):
            signal.raise_signal(signal.SIGHUP)
            assert not site.stopping
            signal.raise_signal(signal.SIGTERM)
            assert site.stopping
    finally:
        signal.signal(signal.SIGHUP, before)


def test_one_failed_listing_does_not_end_a_cold_campaign(tmp_path, monkeypatch):
    fake, failed = Fake({"c0-layer-0"}), []
    listing = Fake.owned_servers

    def once(self, key=None):
        if not failed:
            failed.append(key)
            raise ConnectionError("api down")
        return listing(self, key)

    monkeypatch.setattr(Fake, "owned_servers", once)
    out = go(tmp_path, cold.Cold, cold.plan(1, cold.ARMS), fake=fake, consumers=1)
    assert out.status == "complete" and failed == ["c0-layer"] and len(events(out, "arm_result")) == 5


@pytest.mark.parametrize(
    "command", [["run", "cold", "--reps", "1", "--vms", "2"], ["prepare"], ["run", "reuse", "--reps", "1"]]
)
def test_the_command_works_from_start_to_end(tmp_path, monkeypatch, command):
    class Everything:
        def __contains__(self, item):
            return True

    fake = Fake()
    fake.partial = Everything()  # consoles are complete at once, so nothing sleeps
    monkeypatch.setattr(cli, "Cloud", lambda site, marker: fake)
    monkeypatch.setattr(campaign, "DELETE_WAIT_S", 0)
    config, output = tmp_path / "site.json", tmp_path / "new" / "out"
    until = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 90000))
    config.write_text(json.dumps({**SITE, "approved_until": until, "lock_file": str(tmp_path / "lock")}))
    umask = os.umask(0o022)
    try:
        assert cli.main([*command, "--config", str(config), "--output", str(output), "--hours", "24"]) == 0
    finally:
        os.umask(umask)
    rows = [json.loads(x) for x in (output / "ledger.jsonl").read_text().splitlines()]
    begin, last = rows[0], rows[-1]
    assert begin["event"] == "begin" and len(begin["guest_sha256"]) == len(begin["workload_sha256"]) == 64
    assert {"commit", "uncommitted", "source_sha256", "settings_sha256", "inputs"} <= set(begin)
    assert last["event"] == "remaining" and last["servers"] == [] and not fake.s
    assert json.loads((output / "state.json").read_text())["status"] == "complete"
    assert output.stat().st_mode & 0o077 == 0
    assert json.loads((output / "storage.jsonl").read_text().splitlines()[0])["checks"] == []
    if command[1:2] == ["cold"]:
        assert "| layer | 1/1 | 1/1 |" in report.render([output])
    if command == ["prepare"]:
        art = json.loads((output / "prepared.json").read_text())
        assert cli.PREPARED <= set(art) and last["images"] == [art["image"]]
    else:
        assert not (last["volumes"] or last["snapshots"] or last["images"])


def test_the_result_says_when_vms_are_left(tmp_path, monkeypatch, capsys):
    fake = Fake()
    fake.s, fake.immortal = {"a": ("a", {}, []), "b": ("b", {}, [])}, {"a"}
    run, _ = clocked(tmp_path, cold.Cold, fake, consumers=1)
    monkeypatch.setattr(cli, "specs_of", lambda args: [])
    error, state = outcome_of(tmp_path, run, lambda specs: "complete")
    assert isinstance(error, SystemExit) and "'a'" in capsys.readouterr().err
    assert state["status"] == "vms_left" and state["servers"] == ["a"]


# cloud adapter and settings


def missing(*a, **k):
    raise type("NotFoundException", (Exception,), {})("gone")


def resource(**changes):
    base = {"id": "1", "project_id": SITE["project_id"], "name": "m-r0-g1-0", "metadata": {"palimpsest_proof": "m"},
            "attachments": [], "status": "available"}  # fmt: skip
    return types.SimpleNamespace(**{**base, **changes})


@pytest.mark.parametrize(
    "foreign", [{"project_id": "f" * 32}, {"metadata": {"palimpsest_proof": "other"}}, {"metadata": None}]
)
def test_only_resources_of_this_run_are_listed_or_deleted(monkeypatch, foreign):
    c = sdk(monkeypatch, None, None)
    monkeypatch.setattr(cloud, "_transient", lambda: ())
    row, deleted = resource(**foreign), []
    c.c.compute.get_server = c.c.block_storage.get_volume = c.c.block_storage.get_snapshot = lambda i: row
    for service, name in ((c.c.compute, "server"), (c.c.block_storage, "volume"), (c.c.block_storage, "snapshot")):
        setattr(service, "delete_" + name, lambda *a, **k: deleted.append(a))
    c.c.compute.servers = lambda **k: [row, resource()]
    assert c.owned_servers() == ["1"] == c.owned_servers("r0-g1") and c.owned_servers("r0-g") == []
    for delete in (c.delete_server, c.delete_volume, c.delete_snapshot):
        with pytest.raises(cloud.Stop, match="ownership"):
            delete("1")
    assert not deleted


def missing_time(seconds):
    raise TimeoutError("measurement deadline")


def test_a_failed_upload_can_be_found_and_deleted(monkeypatch):
    c, ids, rows = sdk(monkeypatch, None, None), iter(["1" * 32, "2" * 32]), []
    images = {}

    def start(volume, name, **k):
        iid = next(ids)
        location = "file:///x" if iid[0] == "1" else "rbd://x"
        key = str(cloud.uuid.UUID(iid))
        images[key] = types.SimpleNamespace(id=key, owner=SITE["project_id"], name=name, visibility="private",
                                            status="active", disk_format="raw", direct_url=location)  # fmt: skip
        return {"image_id": iid}

    def listed(**k):
        return [*images.values(), types.SimpleNamespace(id="x", owner="other", name="m-c0-golden")]

    monkeypatch.setattr(cloud, "_transient", lambda: ())
    monkeypatch.setattr(cloud, "absence", lambda get, identity: None)
    c.c.block_storage.get_volume = lambda vid: resource()
    c.c.block_storage.upload_volume_to_image = start
    c.c.image = types.SimpleNamespace(
        images=listed, get_image=images.__getitem__, delete_image=lambda i, **k: images.pop(i)
    )
    made = c.upload("v", "c0-golden", lambda event, **k: rows.append(event), lambda s: s)
    assert made == (str(cloud.uuid.UUID("2" * 32)), 2) and rows == ["upload_failed"]
    assert c.owned_images() == c.owned_images("c0-golden") == list(images) and c.owned_images("c0") == []
    for iid in c.owned_images("c0-golden"):
        c.delete_image(iid, "c0-golden")
    assert not images
    with pytest.raises(TimeoutError):  # no upload may start late
        c.upload("v", "c0-golden", None, missing_time)


def test_ceph_health_accepts_only_known_warnings(monkeypatch):
    state = {
        "health": {"status": "HEALTH_WARN", "checks": {"PG_NOT_DEEP_SCRUBBED": {}}},
        "osdmap": {"num_osds": 3, "num_up_osds": 3, "num_in_osds": 3},
        "pgmap": {"pgs_by_state": [{"state_name": "active+clean"}]},
    }
    monkeypatch.setattr(cloud.Cloud, "ceph", lambda self, *a: state)
    c = cloud.Cloud(settings.parse(SITE), "m")
    assert c.health() == ["PG_NOT_DEEP_SCRUBBED"]
    state["health"]["checks"]["OSD_NEARFULL"] = {}
    with pytest.raises(RuntimeError):
        c.health()
    assert cloud.Cloud(settings.parse({**SITE, "allowed_health_warnings": ["OSD_NEARFULL"]}), "m").health()
    state["osdmap"]["num_up_osds"] = 2
    with pytest.raises(RuntimeError):
        cloud.Cloud(settings.parse({**SITE, "allowed_health_warnings": ["OSD_NEARFULL"]}), "m").health()


def test_check_names_every_problem_with_the_prepared_artifacts(monkeypatch):
    c = sdk(monkeypatch, None, None)
    art = {**PREPARED, "trees": ["t", "t"], "guest_sha256": "g", "base_image_id": SITE["base_image_id"],
           "artifact_format": cold.ARTIFACT_FORMAT}  # fmt: skip
    c.c.image = types.SimpleNamespace(get_image=lambda i: types.SimpleNamespace(status="active", size=20 * 2**30))
    c.c.block_storage.get_snapshot = lambda i: types.SimpleNamespace(status="available", volume_id="T")
    c.c.block_storage.get_volume = lambda i: types.SimpleNamespace(size=12, metadata={"readonly": "True"})
    assert cli.check_prepared(c, art) == []
    assert cli.check_prepared(c, {**art, "guest_sha256": "older"}) == []  # both hashes go into the ledger
    c.c.block_storage.get_snapshot = missing
    problems = cli.check_prepared(c, {**art, "trees": ["t", "u"], "base_image_id": "x", "artifact_format": 0})
    assert len(problems) == 4 and "snapshot is gone" in problems
    assert "blob" in cli.check_prepared(c, {k: v for k, v in art.items() if k != "blob"})[0]


def test_authentication_timeout_is_retried_but_other_errors_are_not(monkeypatch):
    waits, calls = [], []

    def connect(self):
        calls.append(1)
        if len(calls) < 4:
            raise RuntimeError("Request to https://keystone timed out")
        return "conn"

    monkeypatch.setattr(cloud.time, "sleep", waits.append)
    monkeypatch.setattr(cloud.Cloud, "connect", connect)
    assert cloud.Cloud(None, "m").c == "conn" and len(waits) == 3

    def mismatch(self):
        raise cloud.Stop("project mismatch")

    monkeypatch.setattr(cloud.Cloud, "connect", mismatch)
    with pytest.raises(cloud.Stop):
        _ = cloud.Cloud(None, "m").c
    assert len(waits) == 3


def test_a_ceph_query_reaches_the_last_hop_unchanged():
    site = settings.parse({**SITE, "ceph_hops": ["jump", "controller"], "ceph_exec": ["docker", "exec", "a b"]})
    args = ["rbd", "info", "volumes/volume-1; rm -rf $HOME 'x'"]
    argv = cloud.ceph_argv(site, args)
    assert argv[-2] == "jump"
    inner = shlex.split(argv[-1])
    assert inner[:3] == list(cloud.SSH) and inner[-2] == "controller"
    assert shlex.split(inner[-1]) == ["docker", "exec", "a b", *args]
    assert cloud.ceph_argv(settings.parse(SITE), args) == args


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema": "x"}, "schema"),
        ({"typo": 1}, "unknown"),
        ({"network_id": "net"}, "badly formed"),
        ({"max_vms": True}, "max_vms"),
        ({"approved_until": "2027-01-02T00:00:00"}, "UTC offset"),
        ({"ceph_hops": ["-oProxyCommand=x"]}, "host names"),
        ({"ceph_exec": "docker"}, "list"),
        ({"reserved_windows": [["2027-01-02T00:00:00Z", "2027-01-01T00:00:00Z"]]}, "ends before"),
    ],
)
def test_bad_settings_are_refused(change, message):
    with pytest.raises(ValueError, match=message):
        settings.parse({**SITE, **change})
    with pytest.raises(ValueError, match="missing"):
        settings.parse({k: v for k, v in SITE.items() if k != "base_image_id"})


def test_a_campaign_must_fit_the_approved_window():
    window = ["2027-01-01T10:00:00Z", "2027-01-01T12:00:00Z"]
    site = settings.parse({**SITE, "reserved_windows": [window]})
    opened, closed = site.reserved_windows[0]
    site.check_window(opened - 3600, opened)
    site.check_window(closed, site.approved_until)
    for start, end in ((opened - 1, opened + 1), (opened - 9, closed + 9), (closed, site.approved_until + 1),
                       (closed, float("nan")), (closed, closed - 1)):  # fmt: skip
        with pytest.raises(ValueError):
            site.check_window(start, end)


# command line


def run_cli(*args):
    return subprocess.run([sys.executable, str(PACKAGE), *args], capture_output=True, text=True, timeout=60)


def test_plan_needs_no_settings_and_no_cloud():
    out = json.loads(run_cli("plan", "cold", "--reps", "2").stdout)
    assert out["steps"] == 6 and out["order"] == cold.plan(2, cold.DEFAULT_ARMS)
    assert json.loads(run_cli("plan", "rounds", "--reps", "1").stdout)["peak_vms"] == 20
    for wrong in (["--start", "2"], ["--start", "-1"], ["--arms", "layer", "layer"]):
        assert run_cli("plan", "cold", "--reps", "2", *wrong).returncode


def test_too_many_vms_are_refused_before_anything_is_created(tmp_path):
    config, output = tmp_path / "site.json", tmp_path / "out"
    config.write_text(json.dumps(SITE))
    common = ["--config", str(config), "--output", str(output), "--hours", "1"]
    refused = run_cli("run", "cold", "--reps", "1", "--vms", "5", *common)
    assert refused.returncode and "approved 4" in refused.stderr
    config.write_text(json.dumps({**SITE, "approved_until": "2020-01-01T00:00:00Z"}))
    late = run_cli("run", "cold", "--reps", "1", *common)
    assert late.returncode and "approved_until" in late.stderr and not output.exists()


def test_only_one_campaign_runs_at_a_time(tmp_path):
    path = tmp_path / "lock"
    with cli.campaign_lock(path):
        with pytest.raises(SystemExit, match="another"), cli.campaign_lock(path):
            pass
    with cli.campaign_lock(path):
        pass
    path.chmod(0o644)
    with pytest.raises(SystemExit, match="unsafe"), cli.campaign_lock(path):
        pass


def test_the_source_names_no_site():
    """Identifiers and routes belong in the private settings file."""
    for path in PACKAGE.glob("*.py"):
        text = path.read_text()
        assert not re.search(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-", text), path.name
        assert "Path.home" not in text and "/Users/" not in text, path.name


# guest


@pytest.mark.parametrize("name", ["reuse_guest.py", "cold_guest.py"])
@pytest.mark.parametrize("late", [0, 1, 5, 99])
def test_the_guest_waits_until_udev_probed_the_golden_root(name, late):
    tree = ast.parse((PACKAGE / name).read_text())
    fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "golden_root")
    calls = []

    def disk(vid, gib):
        calls.append(vid)
        if len(calls) == 1 and late:
            return {"name": "vdb"}
        root = {"name": "vdb1", "fstype": "ext4" if len(calls) > late else None, "size": 9 * 2**30}
        return {"name": "vdb", "children": [root, {"name": "vdb15", "fstype": "vfat", "size": 1}]}

    env = {
        "disk": disk,
        "time": types.SimpleNamespace(sleep=lambda s: None),
        "subprocess": types.SimpleNamespace(run=lambda *a, **k: None),
    }
    exec(compile(ast.Module([fn], []), name, "exec"), env)
    if late > 60:
        with pytest.raises(RuntimeError, match="not found"):
            env["golden_root"]("v", 20)
    else:
        assert env["golden_root"]("v", 20)[1]["name"] == "vdb1"
