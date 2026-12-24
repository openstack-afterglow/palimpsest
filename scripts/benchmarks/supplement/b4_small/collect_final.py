"""Final tables of the 10-round deployment and the empty-cache build-to-compute campaigns. Reads ledgers only.

Usage: collect_final.py LEDGER_ROOT CEPH_JSONL BUILD_EVENTS_JSONL RESULTS_DIR
Every finished batch/arm is counted, failures included. A run is `disturbed` when it overlaps a sampled Ceph stall
(SLOW_OPS or laggy PGs), a scheduled Ceph load test, or a GPU image build of the same project; tables show all runs and
the undisturbed ones. Host hashes become labels and errors are reduced to their class, because the repository is public.
"""
import csv
import json
import statistics as st
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import collect

ROUNDS, COLD, SIZES = ("rounds10", "rounds10b", "rounds10c"), ("cold10", "cold10b"), (1, 2, 4, 10, 20)
KST = timezone(timedelta(hours=9))
# Weekday load tests start 13:30, 13:55, 20:30, 20:55 KST; their length is not in the ledgers, 45 minutes from the first is assumed.
LOAD = ((13 * 60 + 30, 14 * 60 + 15), (20 * 60 + 30, 21 * 60 + 15))


def lines(path):
    return [json.loads(x) for x in Path(path).read_text().splitlines() if x.strip()]


def stamp(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def stalls(path):
    out = []
    for r in lines(path):
        states = r.get("pgs") or {}
        if "SLOW_OPS" in (r.get("checks") or []) or any("laggy" in s for s in states):
            out.append(stamp(r["t"]))
    return out


def builds(path):
    out, begin = [], None
    for r in lines(path):
        if not str(r.get("label", "")).startswith("g-torch"):
            continue
        if r["event"] == "build-accepted":
            begin = stamp(r["t"])
        elif r["event"] == "build-done" and begin:
            out.append((begin, stamp(r["t"])))
            begin = None
    return out


def disturbance(begin, end, stalled, building):
    why = []
    if any(begin <= t <= end for t in stalled):
        why.append("stall")
    t = datetime.fromtimestamp(begin, KST)
    a, b = t.hour * 60 + t.minute, t.hour * 60 + t.minute + (end - begin) / 60
    if t.weekday() < 5 and any(a < hi and b > lo for lo, hi in LOAD):
        why.append("load-test")
    if any(begin < hi and end > lo for lo, hi in building):
        why.append("gpu-build")
    return "+".join(why)


def spread(values, digits=0):
    if not values:
        return "–"
    f = f"{{:.{digits}f}}".format
    return f"{f(st.median(values))} ({f(min(values))}–{f(max(values))})"


def main(argv):
    root, out = Path(argv[0]), Path(argv[3])
    stalled, building = stalls(argv[1]), builds(argv[2])
    vms, batches, sources = [], [], {}
    for stage in ROUNDS:
        events, digest = collect.read(root / stage)
        sources[stage] = digest
        vms += collect.vm_rows(stage, events)
        begin = {e["id"]: e["time_ns"] / 1e9 for e in events if e["event"] == "batch_start"}
        for e in events:
            if e["event"] == "batch_result":
                batches.append({"stage": stage, "batch": e["id"], "round": e["round"], "path": e["path"], "c": e["c"], "ok": e["ok"],
                                "failed": e["failed"], "wall_s": round(e["wall_s"], 1) if not e["failed"] else "",
                                "disturbed": disturbance(begin[e["id"]], e["time_ns"] / 1e9, stalled, building)})
    cold = []
    for stage in COLD:
        events, digest = collect.read(root / stage)
        sources[stage] = digest
        begin = {e["id"]: e["time_ns"] / 1e9 for e in events if e["event"] == "arm_start"}
        for e in events:
            if e["event"] == "arm_result":
                cold.append({"stage": stage, "rep": e["rep"], "path": e["arm"], "ok": int(not e["failed"]), "vms_ok": e["ok"], "vms": e["requested"],
                             **{k: round(e[k], 1) if e.get(k) else "" for k in ("built_s", "artifact_ready_s", "all_computed_s")},
                             "error": str(e["failed"] or "").split(":")[0],
                             "disturbed": disturbance(begin[e["id"]], e["time_ns"] / 1e9, stalled, building)})
    for name, rows in (("rounds_vms", vms), ("rounds_batches", batches), ("cold", cold)):
        with (out / f"{name}.csv").open("w", newline="") as f:
            w = csv.DictWriter(f, list(rows[0]), lineterminator="\n")
            w.writeheader()
            w.writerows(rows)
    (out / "final_sources.json").write_text(json.dumps(sources, indent=1) + "\n")

    text = ["| 동시 VM | 골든 성공 VM | 레이어 성공 VM | 골든, 초 | 레이어, 초 | 짝 | 레이어−골든, 초 | 레이어가 빠른 짝 |", "|---:|---:|---:|---:|---:|---:|---:|---:|"]
    calm = [text[0].replace("골든 성공 VM | 레이어 성공 VM | ", ""), "|---:|---:|---:|---:|---:|---:|"]
    for c in SIZES:
        def pick(path, quiet=False, c=c):
            return [b for b in batches if b["c"] == c and b["path"] == path and not (quiet and b["disturbed"])]

        def pairs(quiet=False, pick=pick):
            # A pair is two adjacent, fully successful batches of one round in the SAME run (an orphan of a stopped run has no partner).
            g = {(b["stage"], b["round"]): b["wall_s"] for b in pick("golden", quiet) if not b["failed"]}
            return [b["wall_s"] - g[b["stage"], b["round"]] for b in pick("layer", quiet) if not b["failed"] and (b["stage"], b["round"]) in g]

        def wall(path, quiet=False, pick=pick):
            return spread([b["wall_s"] for b in pick(path, quiet) if not b["failed"]])

        def vm(path, pick=pick):
            return f"{sum(b['ok'] for b in pick(path))}/{sum(b['ok'] + b['failed'] for b in pick(path))}"

        p, q = pairs(), pairs(True)
        text.append(f"| {c} | {vm('golden')} | {vm('layer')} | {wall('golden')} | {wall('layer')} | {len(p)} | {spread(p)} | {sum(x < 0 for x in p)}/{len(p)} |")
        calm.append(f"| {c} | {wall('golden', True)} | {wall('layer', True)} | {len(q)} | {spread(q)} | {sum(x < 0 for x in q)}/{len(q)} |")
    names = {"layer": "레이어", "golden": "골든 이미지", "docker-layer": "Docker 레이어 변환"}
    path = ["| 경로 | 성공 회차 | 빌드까지, 초 | 배포 준비까지, 초 | VM 4대 연산까지, 초 | 방해 없는 회차만: 연산까지, 초 (회차) |", "|---|---:|---:|---:|---:|---:|"]
    for arm, label in names.items():
        rows = [r for r in cold if r["path"] == arm]
        good = [r for r in rows if r["ok"]]
        quiet = [r["all_computed_s"] for r in good if not r["disturbed"]]
        path.append(f"| {label} | {len(good)}/{len(rows)} | " + " | ".join(spread([r[k] for r in good]) for k in ("built_s", "artifact_ready_s", "all_computed_s"))
                    + f" | {spread(quiet)} ({len(quiet)}) |")
    failed = [f"- `{b['stage']}` {b['batch']}: {b['failed']}/{b['c']}대 실패, 방해: {b['disturbed'] or '관측 없음'}" for b in batches if b["failed"]]
    failed += [f"- `{r['stage']}` {r['rep'] + 1}회차 {names[r['path']]}: {r['error']}, 방해: {r['disturbed'] or '관측 없음'}" for r in cold if not r["ok"]]
    body = "\n".join(["### 모든 배치", "", *text, "", "### 방해가 관측되지 않은 배치만", "", *calm, "", "### 빈 캐시 전체 경로", "", *path, "", "### 실패", "", *failed]) + "\n"
    (out / "final_summary.md").write_text(body)
    print(body)
    print("disturbed batches", sum(bool(b["disturbed"]) for b in batches), "of", len(batches), "| cold", sum(bool(r["disturbed"]) for r in cold), "of", len(cold))
    print("builds", [(datetime.fromtimestamp(a, KST).strftime("%d %H:%M"), datetime.fromtimestamp(b, KST).strftime("%d %H:%M")) for a, b in building])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
