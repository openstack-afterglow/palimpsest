"""Raw campaign ledgers -> inputs/steps-corrected.csv (one row per build or upload attempt, with its exposure to Ceph
stalls) and inputs/reuse-corrected.csv (one row per change of the reuse campaign).

inputs/steps.csv and inputs/reuse.csv are the tables of 2026-12-25 and stay as they were: their stage times held the deletion
of builder boot disks, and their builds were placed up to some minutes too late on the Ceph time line. The builds of the `cold`
campaign still hold one such deletion each; its ledger cannot separate it.

Usage: extract_steps.py SUPPLEMENT_DIR OUT_DIR. Reads only. Names and IDs stay behind; the error text is reduced to a class.
"""
import sys
from pathlib import Path

from extract import ceph, rows, write

COLD, REUSE = ("cold-pilot", "cold10", "cold10b"), ("reuse-pilot2", "reuse5", "reuse-extra")
COLD_STEP = {"layer": "build-layer", "golden": "build-golden", "docker-layer": "build-docker-layer"}


def exposure(state, a, b):
    """Seconds of [a, b] whose nearest preceding Ceph sample was slow; None when the sampler has a gap > 10 min there."""
    total, seen = 0.0, 0.0
    for s, nxt in zip(state, state[1:], strict=False):
        left, right = max(a, s["t"]), min(b, nxt["t"])
        if right > left and nxt["t"] - s["t"] < 600:
            seen += right - left
            total += (right - left) * s["slow"]
    return total if seen > 0.8 * (b - a) else None


def cold(run, ledger):
    begun, built, tries = {}, {}, {}
    for r in ledger:
        t, kind, key = r["time_ns"] / 1e9, r["event"], r.get("id")
        if kind == "arm_start":
            begun[key] = (t, r["arm"], r["rep"])
        elif kind == "built":
            built[key] = tries[key] = t
            yield run, begun[key][2], COLD_STEP[begun[key][1]], begun[key][0], t, 1
        elif kind == "upload_failed":
            yield run, begun[key][2], "upload", tries[key], t, 0
            tries[key] = t
        elif kind == "uploaded":
            yield run, begun[key][2], "upload", tries[key], t, 1
        elif kind == "arm_result" and r["failed"] and key not in built:
            yield run, r["rep"], COLD_STEP[r["arm"]], begun[key][0], t, 0


def starts(stage, end, leaks):
    """Start of every build of a stage, from the end of its last check. The stage event itself was written only after the test
    VMs had been deleted, and a builder's boot disk was deleted after every build; neither belongs to a build. A deletion that
    was given up after about 370 s left a `leaked` event; the rest of the waiting is shared by the other builds."""
    begin = end - stage["verified_s"]
    waits, at, total = [], begin, stage["ready_s"] - sum(b["seconds"] for b in stage["builds"])
    usual = 3.3  # only to find which build a leak follows; replaced below
    for b in stage["builds"]:
        at += b["seconds"]
        waits.append(next((x - at for x in leaks if 300 < x - at < 450), None))
        at += waits[-1] or usual
    normal = [w for w in waits if w is None]
    usual = (total - sum(w for w in waits if w)) / len(normal) if normal else 0.0
    if not -1 < usual < 30:
        raise SystemExit(f"{stage['id']} {stage['stage']}: deletion waits do not add up")
    at = begin
    for b, w in zip(stage["builds"], waits, strict=True):
        yield at, b
        at += b["seconds"] + (usual if w is None else w)


def reuse(run, ledger):
    last, ends, leaks = {}, {}, [r["time_ns"] / 1e9 for r in ledger if r["event"] == "leaked" and r["what"] == "builder-boot"]
    for r in ledger:
        t, kind, key = r["time_ns"] / 1e9, r["event"], r.get("id")
        if kind == "arm_start":
            last[key] = t
        elif kind == "verified":
            ends[key, r["stage"]] = t
        elif kind == "stage_result":
            for at, b in starts(r, ends[key, r["stage"]], leaks):  # one builder at a time, in this order
                yield run, r["rep"], b["action"], at, at + b["seconds"], 1
            last[key] = t
        elif kind == "arm_result" and r["failed"]:
            yield run, r["rep"], f"unfinished-{r['arm']}", last[key], t, 0


def change(r):
    """One stage without the deletion of builder boot disks, which the stage clock had included."""
    ready = sum(b["seconds"] for b in r["builds"])
    removed = r["ready_s"] - ready
    return {"rep": r["rep"], "stage": r["stage"], "arm": r["arm"], "ready_s": round(ready, 1), "verified_s": round(r["verified_s"] - removed, 1),
            "new_mib": round(sum(b["allocated_bytes"] for b in r["builds"]) / 2**20, 1), "removed_s": round(removed, 1)}


def main(src, out):
    src, out = Path(src), Path(out)
    state, table = ceph(src), []
    for runs, read in ((COLD, cold), (REUSE, reuse)):
        for run in runs:
            for name, rep, step, a, b, ok in read(run, rows(src / "b4-small-20261222" / run / "ledger.jsonl")):
                slow = exposure(state, a, b)
                table.append({"run": name, "rep": rep, "step": step, "t0": round(a - state[0]["t"]), "seconds": round(b - a, 1),
                              "stall_s": "" if slow is None else round(slow, 1), "ok": ok})
    changes = [change(r) for r in rows(src / "b4-small-20261222/reuse5/ledger.jsonl") if r["event"] == "stage_result"]
    write(out / "steps-corrected.csv", table)
    write(out / "reuse-corrected.csv", changes)
    print("steps", len(table), "changes", len(changes))


if __name__ == "__main__":
    main(*sys.argv[1:])
