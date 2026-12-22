import base64, json, re, threading, zlib
import rounds
from rounds import Rounds, b4, round_batches

class Fake:
    def __init__(s, bad=()): s.bad, s.v, s.s, s.l, s.n = set(bad), {}, {}, threading.Lock(), 0
    def preflight(s, cores, vols): return {}
    def volume(s, name, size, image=None, snapshot=None):
        with s.l: s.n += 1; i = f"v{s.n}"; s.v[i] = name; return i
    def readonly(s, v): pass
    def server(s, key, ud, vols, begin):
        with s.l: s.n += 1; i = f"s{s.n}"; s.s[i] = (key, ud)
        return i, "h", 1.0
    def console(s, i):
        key, ud = s.s[i]
        if key in s.bad: return "boom"
        cfg = json.loads(json.loads(base64.b64decode(ud).decode().split("\n", 1)[1])["write_files"][0]["content"])
        proof = dict(success=True, framework_version="2.8.0+cpu", tensor_device="cpu", iterations=10, checked_elements=1024**2, checksum=2*1024**3, max_abs_error=0)
        return "B1RESULT " + base64.b64encode(zlib.compress(json.dumps(dict(nonce=cfg["nonce"], arm=cfg["arm"], ok=True, proof=proof)).encode())).decode()
    def parent(s, v): return {"image": "x"}
    def delete_server(s, i): del s.s[i]
    def delete_volume(s, v): del s.v[v]
    def servers_named(s, key): return [i for i, (k, _) in s.s.items() if k == key]
    def volumes_named(s, key): return [i for i, n in s.v.items() if n in (key + "-boot", key + "-store")]
    def list_owned(s): return list(s.s), list(s.v), []

def go(tmp_path, bad, sizes, n):
    t = [0.0]; f = Fake(bad)
    o = Rounds(f, tmp_path / "l", end=1e9, marker="m", argv=[], build={"blob": "b", "blob_bytes": 1}, template_store="T", golden_image="g",
               base_image="u", guest="", store_snapshot="S", out=tmp_path, clock=lambda: t[0], monotonic=lambda: t[0], sleep=lambda s: t.__setitem__(0, t[0] + s))
    err = None
    try: o.run_rounds(sizes, n); o.cleanup()
    except b4.Stop as e: err = e
    return f, o, [json.loads(x) for x in (tmp_path / "l").read_text().splitlines()], err

def test_failure_is_recorded_and_run_continues(tmp_path):
    f, o, rows, err = go(tmp_path, {"r0-l4-2"}, [1, 4], 2)
    res = [r for r in rows if r["event"] == "batch_result"]
    assert err is None and len(res) == 8 and sum(r["failed"] for r in res) == 1
    assert next(r for r in res if r["id"] == "r0-l4")["wall_s"] is None
    assert not f.s and set(f.v) == o.keep and len(o.keep) == 2
    assert (tmp_path / "console-r0-l4-2.txt").read_text() == "boom"

def test_dead_batches_stop(tmp_path):
    f, o, rows, err = go(tmp_path, {f"r{r}-{p}1-0" for r in range(9) for p in "gl"}, [1], 9)
    assert err and sum(r["event"] == "batch_result" for r in rows) == 3

def test_order_alternates_and_pairs():
    for size in range(5):
        firsts = []
        for r in range(10):
            b = round_batches(r, [1, 2, 4, 10, 20])
            assert all(b[i]["c"] == b[i + 1]["c"] and b[i]["path"] != b[i + 1]["path"] for i in range(0, 10, 2))
            firsts.append([x["path"] for x in b[::2]])
        assert {tuple(x) for x in firsts} == {tuple(firsts[0]), tuple(firsts[1])}


def test_authentication_timeout_is_retried_but_other_errors_are_not(monkeypatch):
    import pytest
    import rounds, small
    calls, waits = [], []

    def flaky(self):
        calls.append(1)
        if len(calls) < 4:
            raise RuntimeError("Request to https://keystone timed out")
        return "conn"

    monkeypatch.setattr(small.SmallCloud, "c", property(flaky), raising=False)
    monkeypatch.setattr(rounds.time, "sleep", waits.append)
    cloud = object.__new__(rounds.Cloud)
    assert cloud.c == "conn" and len(waits) == 3
    monkeypatch.setattr(small.SmallCloud, "c", property(lambda self: (_ for _ in ()).throw(RuntimeError("project mismatch"))), raising=False)
    with pytest.raises(RuntimeError, match="project mismatch"):
        cloud.c
    assert len(waits) == 3


def test_lost_lineage_and_slow_delete_do_not_stop_the_campaign(tmp_path, monkeypatch):
    tries = {}

    def parent(self, v):
        raise TimeoutError("ssh")

    def delete_volume(self, v):
        tries[v] = tries.get(v, 0) + 1
        if self.v[v].startswith("r0-g4-1") and tries[v] <= 4 or self.v[v].startswith("r0-g1-") and tries[v] == 1:
            raise TimeoutError("absence not verified")
        del self.v[v]

    monkeypatch.setattr(Fake, "parent", parent)
    monkeypatch.setattr(Fake, "delete_volume", delete_volume)
    f, o, rows, err = go(tmp_path, set(), [1, 4], 1)
    assert err is None and sum(r["event"] == "batch_result" for r in rows) == 4
    assert [r["key"] for r in rows if r["event"] == "release_deferred"] == ["r0-g4-1"]
    assert all("unverified" in r["parent"] for r in rows if r["event"] == "clone")
    assert not f.s and not f.v  # the final cleanup removed the deferred volume


def test_ownership_mismatch_still_stops(tmp_path, monkeypatch):
    def refuse(self, i):
        raise b4.Stop("server ownership")

    monkeypatch.setattr(Fake, "delete_server", refuse)
    assert "ownership" in str(go(tmp_path, set(), [1], 1)[3])


def test_resume_skips_only_complete_pairs_of_the_first_round():
    seen = []

    class Dry(Rounds):
        def __init__(self): self.end = 1e9
        def one(self, spec): seen.append((spec["round"], spec["c"]))
        def rec(self, *a, **k): pass
        def clock(self): return 0
        def monotonic(self): return 0

    Dry().run_rounds([1, 2, 4, 10, 20], 7, 5, 3)
    assert len(seen) == 14 and [c for r, c in seen if r == 5] == [b["c"] for b in round_batches(5, [1, 2, 4, 10, 20])[6:]]
