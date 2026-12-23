"""Raw campaign ledgers -> inputs/steps.csv (one row per build or upload attempt, with its exposure to Ceph
stalls) and inputs/reuse.csv (one row per change of the reuse campaign).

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


def reuse(run, ledger):
    last = {}
    for r in ledger:
        t, kind, key = r["time_ns"] / 1e9, r["event"], r.get("id")
        if kind == "arm_start":
            last[key] = t
        elif kind == "stage_result":
            at = t - r["verified_s"]
            for b in r["builds"]:  # one builder at a time, in this order
                yield run, r["rep"], b["action"], at, at + b["seconds"], 1
                at += b["seconds"]
            last[key] = t
        elif kind == "arm_result" and r["failed"]:
            yield run, r["rep"], f"unfinished-{r['arm']}", last[key], t, 0


def main(src, out):
    src, out = Path(src), Path(out)
    state, table = ceph(src), []
    for runs, read in ((COLD, cold), (REUSE, reuse)):
        for run in runs:
            for name, rep, step, a, b, ok in read(run, rows(src / "b4-small-20261222" / run / "ledger.jsonl")):
                slow = exposure(state, a, b)
                table.append({"run": name, "rep": rep, "step": step, "t0": round(a - state[0]["t"]), "seconds": round(b - a, 1),
                              "stall_s": "" if slow is None else round(slow, 1), "ok": ok})
    changes = [{"rep": r["rep"], "stage": r["stage"], "arm": r["arm"], "ready_s": round(r["ready_s"], 1), "verified_s": round(r["verified_s"], 1),
                "new_mib": round(sum(b["allocated_bytes"] for b in r["builds"]) / 2**20, 1)}
               for r in rows(src / "b4-small-20261222/reuse5/ledger.jsonl") if r["event"] == "stage_result"]
    write(out / "steps.csv", table)
    write(out / "reuse.csv", changes)
    print("steps", len(table), "changes", len(changes))


if __name__ == "__main__":
    main(*sys.argv[1:])
