"""Offline tests for cold.py with a fake cloud that enforces RBD-like dependency order."""
import base64
import contextlib
import json
import threading
import zlib

import cold


class Fake:
    def __init__(self, bad=()):
        self.bad, self.n, self.lock, self.big, self.attached = set(bad), 0, threading.Lock(), False, []
        self.v, self.s, self.snap, self.img, self.parent_of = {}, {}, {}, {}, {}

    def new(self, table, kind, value):
        with self.lock:
            self.n += 1
            ident = f"{kind}{self.n:09d}"
            table[ident] = value
            return ident

    def preflight(self, cores, volumes):
        return {}

    def volume(self, name, size, image=None, snapshot=None):
        assert snapshot is None or snapshot in self.snap
        vid = self.new(self.v, "v", name)
        self.parent_of[vid] = snapshot or image
        return vid

    def readonly(self, vid):
        assert vid in self.v

    def snapshot(self, vid):
        return self.new(self.snap, "p", vid)

    def upload(self, vid, key, rec):
        return self.new(self.img, "i", key), 1

    @contextlib.contextmanager
    def build_flavor(self):
        self.big = True
        yield
        self.big = False

    def server(self, key, user_data, volumes, begin):
        body = json.loads(base64.b64decode(user_data).decode().split("\n", 1)[1])
        cfg = json.loads(body["write_files"][0]["content"])
        assert cfg["arm"].startswith("build-") == self.big
        assert body.get("packages") == cold.PACKAGES.get(cfg["arm"])
        return self.new(self.s, "s", (key, cfg)), "h", 1.0

    def attach(self, server, volume):
        self.attached.append(volume)

    def console(self, sid):
        key, cfg = self.s[sid]
        row = {"nonce": cfg["nonce"], "arm": cfg["arm"]}
        if key in self.bad:
            row.update(ok=False, error="RuntimeError", detail="x")
        else:
            version = "2.8.0+cpu" if cfg["arm"] in ("layer", "golden") else "2.8.0+cu126"
            row.update(ok=True, phases={}, blob="b", blob_bytes=1, proof=dict(
                success=True, framework_version=version, tensor_device="cpu", iterations=10, checked_elements=1024**2,
                checksum=2 * 1024**3, max_abs_error=0, elapsed_seconds=1))
        return "B1ATTACH " + cfg["nonce"] + "\nB1RESULT " + base64.b64encode(zlib.compress(json.dumps(row).encode())).decode()

    def delete_server(self, sid):
        del self.s[sid]

    def delete_volume(self, vid):
        assert vid not in self.snap.values(), "a snapshot still depends on it"
        del self.v[vid]

    def delete_snapshot(self, sid):
        assert not any(self.parent_of[v] == sid for v in self.v), "clones still depend on it"
        del self.snap[sid]

    def delete_image(self, iid, key):
        assert not any(self.parent_of[v] == iid for v in self.v), "clones still depend on it"
        del self.img[iid]

    def owned_servers(self, key):
        return [i for i, (k, _) in self.s.items() if k.startswith(key + "-")]

    def owned_volumes(self, key):
        return [i for i, n in self.v.items() if n.startswith(key + "-")]


def go(tmp_path, bad=(), reps=4, end=1e9):
    t = [0.0]
    fake = Fake(bad)
    run = cold.Cold(fake, tmp_path / "l", end=end, marker="m", argv=[], base_image="u", guest="", out=tmp_path, wheel="w",
                    ref="r", consumers=3, clock=lambda: t[0], monotonic=lambda: t[0],
                    sleep=lambda s: t.__setitem__(0, t[0] + s))
    status = run.run_cold(cold.plan(reps, cold.ARMS))
    path = tmp_path / "l"
    return fake, status, [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_all_arms_complete_and_leave_nothing(tmp_path):
    fake, status, rows = go(tmp_path)
    results = [r for r in rows if r["event"] == "arm_result"]
    assert status == "complete" and len(results) == 16
    assert all(r["ok"] == 3 and "all_computed_s" in r for r in results)
    assert not (fake.s or fake.v or fake.snap or fake.img) and len(fake.attached) == 12
    assert {cold.plan(4, cold.ARMS)[4 * r]["arm"] for r in range(4)} == set(cold.ARMS)


def test_failures_are_recorded_kept_and_a_dead_arm_is_skipped(tmp_path):
    fake, _, rows = go(tmp_path, {f"c{r}-golden-build" for r in range(9)} | {"c0-layer-1"}, reps=5)
    results = {r["id"]: r for r in rows if r["event"] == "arm_result"}
    assert results["c0-layer"]["ok"] == 2 and "all_computed_s" not in results["c0-layer"]
    assert results["c1-layer"]["ok"] == 3
    assert sum(r["event"] == "arm_skipped" for r in rows) == 2 and not fake.s
    kept = {"-".join(n.split("-")[:2]) for n in fake.v.values()}
    assert kept == {"c0-layer", "c0-golden", "c1-golden", "c2-golden"}


def test_no_arm_starts_without_time_to_finish(tmp_path):
    assert go(tmp_path, end=4000)[1] == "window_end"


def test_resume_keeps_the_original_order_and_a_stuck_delete_does_not_stop(tmp_path, monkeypatch):
    assert cold.plan(10, cold.ARMS, 4) == cold.plan(10, cold.ARMS)[16:]
    original = Fake.delete_volume

    def stuck(self, vid):
        if self.v[vid].startswith("c0-layer-0") if isinstance(self.v[vid], str) else "c0-layer-0" in str(self.v[vid]):
            raise TimeoutError("absence not verified")
        original(self, vid)

    monkeypatch.setattr(Fake, "delete_volume", stuck)
    _, status, rows = go(tmp_path)
    assert status == "complete" and sum(r["event"] == "arm_result" for r in rows) == 16
    assert [r["id"] for r in rows if r["event"] == "leaked"] == ["c0-layer"]
