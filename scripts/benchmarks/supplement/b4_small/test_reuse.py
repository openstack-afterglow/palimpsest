"""Offline tests for reuse.py: fake cloud that tracks contents and enforces clone dependencies."""
import base64
import contextlib
import json
import threading
import zlib

import reuse


class Fake:
    def __init__(self, bad=(), stuck=()):
        self.bad, self.stuck, self.n, self.lock, self.partial = set(bad), set(stuck), 0, threading.Lock(), set()
        self.v, self.s, self.snap = {}, {}, {}

    def new(self, table, kind, value):
        with self.lock:
            self.n += 1
            table[f"{kind}{self.n:09d}"] = value
            return f"{kind}{self.n:09d}"

    def preflight(self, cores, volumes):
        return {}

    def volume(self, name, size, image=None, snapshot=None):
        content = dict(self.v[self.snap[snapshot]]["content"]) if snapshot else {}
        return self.new(self.v, "v", {"name": name, "size": size, "parent": snapshot, "content": content})

    def readonly(self, vid):
        assert vid in self.v

    def settled(self, vid):
        assert vid in self.v

    def snapshot(self, vid):
        return self.new(self.snap, "p", vid)

    def allocated(self, vid):
        return self.v[vid]["size"]

    @contextlib.contextmanager
    def build_flavor(self):
        yield

    def server(self, key, user_data, volumes, begin):
        body = json.loads(base64.b64decode(user_data).decode().split("\n", 1)[1])
        return self.new(self.s, "s", (key, json.loads(body["write_files"][0]["content"]), volumes)), "h", 1.0

    def attach(self, server, volume):
        cfg, content = self.s[server][1], self.v[volume]["content"]
        assert cfg["target"] == volume and cfg["target_gib"] == self.v[volume]["size"]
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
        else:
            row.update(blob="b", blob_bytes=1)
            if cfg["arm"] in ("build-variant", "build-golden", "patch-model"):
                row["expect"] = {"bytes": 1, "sum": cfg["model_seed"], "matmul": 0}
        text = "B1ATTACH " + cfg["nonce"] + "\nB1RESULT " + base64.b64encode(zlib.compress(json.dumps(row).encode())).decode()
        if sid not in self.partial:  # the first read catches the line half printed
            self.partial.add(sid)
            return text[:-21]
        return text

    def delete_server(self, sid):
        del self.s[sid]

    def delete_volume(self, vid):
        assert vid not in self.snap.values(), "a snapshot still depends on it"
        if self.v[vid]["name"] in self.stuck:
            raise TimeoutError("absence not verified")
        del self.v[vid]

    def delete_snapshot(self, sid):
        assert not any(v["parent"] == sid for v in self.v.values()), "a clone still depends on it"
        del self.snap[sid]

    def owned_servers(self, key):
        return [i for i, row in self.s.items() if row[0].startswith(key + "-")]

    def owned_volumes(self, key):
        return [i for i, row in self.v.items() if row["name"].startswith(key + "-")]


def go(tmp_path, reps=3, **kw):
    t, fake = [0.0], Fake(**kw)
    run = reuse.Reuse(fake, tmp_path / "l", end=1e9, marker="m", argv=[], base_image="u", guest="", out=tmp_path, wheel="w",
                      ref=None, consumers=4, clock=lambda: t[0], monotonic=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    status = run.run_reuse(reps)
    return fake, status, [json.loads(x) for x in (tmp_path / "l").read_text().splitlines()]


def test_every_arm_deploys_the_right_content_and_leaves_nothing(tmp_path):
    fake, status, rows = go(tmp_path)
    assert status == "complete" and not (fake.s or fake.v or fake.snap)
    assert [r["failed"] for r in rows if r["event"] == "arm_result"] == [None] * 9
    count = {(r["arm"], r["stage"]): len(r["builds"]) for r in rows if r["event"] == "stage_result"}
    assert [count["layer", s] for s in ("initial", "change_model", "change_common")] == [5, 1, 1]
    for arm in ("golden-fresh", "golden-patch"):
        assert [count[arm, s] for s in ("initial", "change_model", "change_common")] == [4, 1, 4]
    assert sum(r["event"] == "verified" for r in rows) == 9 * 9
    assert len({r["arm"] for r in rows if r["event"] == "arm_start" and r["id"][-1] and r["rep"] == 0}) == 3


def test_a_stuck_delete_is_a_leak_not_a_lost_campaign(tmp_path):
    _, status, rows = go(tmp_path, stuck={"u0-layer-initial-run1-boot"})
    assert status == "complete" and sum(r["event"] == "arm_result" for r in rows) == 9
    assert any(r["event"] == "leaked" for r in rows)


def test_a_failed_build_keeps_its_volumes_and_the_next_arm_runs(tmp_path):
    fake, _, rows = go(tmp_path, bad={"u0-golden-patch-v2-0-build"})
    failed = [r["id"] for r in rows if r["event"] == "arm_result" and r["failed"]]
    assert failed == ["u0-golden-patch"] and not fake.s
    assert {v["name"].split("-v")[0] for v in fake.v.values()} == {"u0-golden-patch"}
