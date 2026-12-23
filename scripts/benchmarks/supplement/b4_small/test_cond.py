"""Offline tests for cond.py: scheduling by Ceph state, both upload policies, failure records. No cloud, no Ceph."""
import json
from collections import Counter

import pytest

import cond

CALM, STALL = {"checks": [], "pgs": ["active+clean"]}, {"checks": ["SLOW_OPS"], "pgs": ["active+clean", "active+clean+laggy"]}


class Clock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t += s


class Cloud:
    """An upload takes 1500 s and breaks when a stall is active at any moment of it."""

    def __init__(self, clock, state):
        self.clock, self.state, self.images, self.dropped = clock, state, set(), 0

    def upload_once(self, volume, key):
        for _ in range(50):
            self.clock.sleep(30)
            if self.state(self.clock.t) is STALL:
                raise RuntimeError("502")
        self.images.add(key)
        return key

    def delete_image(self, iid, key):
        self.images.remove(iid)

    def drop_failed_image(self, key):
        self.dropped += 1


def make(tmp_path, state, end=1e9):
    clock = Clock()
    cloud = Cloud(clock, state)
    watch = cond.Watch(lambda: state(clock.t), clock.now, clock.sleep)
    prepared = {"image": "i", "build": {}, "store": "s", "snapshot": "p"}
    run = cond.Cond(cloud, tmp_path / "l", end=end, marker="m", argv=[], base_image="u", guest="B", out=tmp_path, wheel="w",
                    prepared=prepared, watch=watch, deploy_guest="D", source="src", clock=clock.now, monotonic=clock.now, sleep=clock.sleep)
    return run, cloud, clock


def rows(tmp_path, event):
    return [r for r in map(json.loads, (tmp_path / "l").read_text().splitlines()) if r["event"] == event]


@pytest.mark.parametrize("status,expected", [(CALM, False), (STALL, True), ({"checks": [], "pgs": ["active+clean+laggy"]}, True),
                                             ({"checks": ["BLUESTORE_SLOW_OP_ALERT"], "pgs": ["active+clean"]}, False)])
def test_what_counts_as_a_stall(status, expected):
    assert cond.stalled(status) is expected


def test_policies_differ_when_started_in_a_stall(tmp_path):
    def state(t):
        return STALL if t < 200 else CALM

    run, cloud, clock = make(tmp_path, state)
    run.watch.look()
    assert "failed 2 times" in run.perform(0, "upload-now", "stall")  # both attempts fall inside the same 200 s stall
    clock.t = 0.0
    run.watch.look()
    assert run.perform(1, "upload-calm", "stall") is None
    now, calm = rows(tmp_path, "op_result")
    assert not now["ok"] and now["seconds"] < 200
    assert calm["attempts"] == 1 and calm["seconds"] >= 200 + cond.CLEAR_S + 1500
    assert not cloud.images


def test_state_after_admission_is_recorded(tmp_path):
    run, cloud, _ = make(tmp_path, lambda t: STALL)
    cloud.preflight = lambda cores, volumes: {}
    run.admit(4)
    run.admit_cold()
    assert [r["stalled"] for r in rows(tmp_path, "admitted")] == [True, True]


def test_upload_now_gives_up_after_two(tmp_path):
    run, cloud, _ = make(tmp_path, lambda t: STALL)
    run.watch.look()
    assert "failed 2 times" in run.perform(0, "upload-now", "stall")
    assert len(rows(tmp_path, "upload_attempt")) == 2 and cloud.dropped == 2 and not cloud.images


def test_scheduler_fills_every_cell_in_its_condition(tmp_path):
    def state(t):
        return STALL if t % 5000 < 300 else CALM

    run, _, clock = make(tmp_path, state)
    seen = []

    def perform(number, op, c):
        seen.append((op, c, state(clock.t) is STALL, run.watch.clear_for()))
        clock.sleep(120)

    run.perform = perform
    assert run.run_cells(3, Counter(), 0, lambda: (lambda: None), lambda: False) == "complete"
    assert Counter(s[:2] for s in seen) == {(op, c): 3 for op in cond.OPS for c in cond.CONDS}
    assert all(is_stall == (c == "stall") for _, c, is_stall, _ in seen)
    assert all(clear >= cond.CALM_S for _, c, _, clear in seen if c == "calm")


def test_unknown_state_pause_and_busy_lock_start_nothing(tmp_path):
    def boom(t):
        raise OSError("ssh")

    for state, lock, paused in ((boom, lambda: (lambda: None), False), (lambda t: CALM, lambda: None, False),
                                (lambda t: CALM, lambda: (lambda: None), True)):
        run, _, _ = make(tmp_path, state, end=20000)
        run.perform = lambda *a: pytest.fail("must not start")
        assert run.run_cells(1, Counter(), 0, lock, lambda paused=paused: paused) == "window_end"


def test_deploy_uses_its_own_guest_and_reports_failed_vms(tmp_path):
    run, _, _ = make(tmp_path, lambda t: CALM)
    guests = []

    def one(spec):
        guests.append(run.guest)
        bad = spec["round"]
        run.rec("batch_result", id="x", failed=bad, wall_s=None if bad else 90.0)

    run.one = one
    assert run.perform(0, "deploy-layer", "calm") is None
    assert "1 of 4" in run.perform(1, "deploy-golden", "stall")
    assert guests == ["D", "D"] and run.guest == "B"
    assert [r["ok"] for r in rows(tmp_path, "op_result")] == [True, False]


def test_resume_counts_finished_operations(tmp_path):
    lines = [{"event": "op_start"}, {"event": "op_result", "op": "upload-now", "cond": "calm"}, {"event": "op_start"}]
    (tmp_path / "ledger.jsonl").write_text("\n".join(map(json.dumps, lines)))
    assert cond.earlier([tmp_path]) == (Counter({("upload-now", "calm"): 1}), 2)
