"""Turn b4_small ledgers into one CSV row per requested VM plus a Markdown summary. Never contacts the cloud.

Usage: collect.py LEDGER_ROOT RESULTS_DIR STAGE...   (STAGE is a directory holding ledger.jsonl)
Failed VMs stay in the CSV (ok=0). Server/volume UUIDs and Nova host hashes are replaced by per-stage labels,
because the repository is public; the SHA-256 of each source ledger is recorded in sources.json.
"""
import csv, hashlib, json, statistics, sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

FIELDS = ["stage", "batch", "round", "path", "concurrency", "state", "vm", "ok", "host", "active_s", "total_s", "batch_wall_s", "requested_utc"]


def read(stage_dir):
    raw = (stage_dir / "ledger.jsonl").read_bytes()
    return [json.loads(x) for x in raw.decode().splitlines() if x.strip()], hashlib.sha256(raw).hexdigest()


def vm_rows(stage, events):
    batches = {e["id"]: e for e in events if e["event"] == "batch_start"}
    # A batch still running has neither a result nor a failure: leave it out instead of counting it as failed.
    walls = {e["id"]: e.get("wall_s") for e in events if e["event"] in ("batch_valid", "batch_result")}
    ended = set(walls) | {e["id"] for e in events if e["event"] == "batch_failed"}
    valid = {e["key"]: e for e in events if e["event"] == "valid"}
    server = {e["key"]: e for e in events if e["event"] == "server"}
    hosts, out = {}, []
    for bid, b in batches.items():
        if bid not in ended:
            continue
        for i in range(b["c"]):
            key = f"{bid}-{i}"
            v, s = valid.get(key), server.get(key)
            host = hosts.setdefault(s["host"], f"h{len(hosts) + 1}") if s else ""
            out.append({"stage": stage, "batch": bid, "round": b["round"], "path": b["path"], "concurrency": b["c"],
                        "state": b["state"], "vm": i, "ok": int(v is not None), "host": host,
                        "active_s": round(s["active_s"], 3) if s else "", "total_s": round(v["total_s"], 3) if v else "",
                        "batch_wall_s": round(walls[bid], 3) if walls.get(bid) else "",
                        "requested_utc": datetime.fromtimestamp(v["request_ns"] / 1e9, timezone.utc).isoformat(timespec="seconds") if v else ""})
    return out


def summary(rows):
    group = defaultdict(list)
    for r in rows:
        group[(r["stage"], r["concurrency"], r["path"])].append(r)
    lines = ["| 실행 | 동시 VM | 방식 | 성공 VM | 배치 수 | 배치 완료 시간 중앙값 (범위), 초 | VM별 완료 중앙값, 초 | ACTIVE까지 중앙값, 초 |", "|---|---:|---|---:|---:|---:|---:|---:|"]
    for (stage, c, path), rs in sorted(group.items(), key=lambda x: (x[0][0], x[0][1], x[0][2])):
        walls = sorted({r["batch"]: r["batch_wall_s"] for r in rs if r["batch_wall_s"] != ""}.values())
        total, active = [r["total_s"] for r in rs if r["ok"]], [r["active_s"] for r in rs if r["active_s"] != ""]
        med = lambda x: f"{statistics.median(x):.1f}" if x else "–"  # noqa: E731
        span = f"{med(walls)} ({walls[0]:.1f}–{walls[-1]:.1f})" if walls else "–"
        lines.append(f"| {stage} | {c} | {'골든' if path == 'golden' else '레이어'} | {sum(r['ok'] for r in rs)}/{len(rs)} | {len({r['batch'] for r in rs})} | {span} | {med(total)} | {med(active)} |")
    return "\n".join(lines) + "\n"


def main(argv):
    root, out = Path(argv[0]), Path(argv[1])
    rows, sources = [], {}
    for stage in argv[2:]:
        events, digest = read(root / stage)
        state = root / stage / "state.json"
        sources[stage] = {"ledger_sha256": digest, "events": len(events), "status": json.loads(state.read_text())["status"] if state.exists() else "running",
                          "errors": [e["error"] for e in events if e["event"] in ("stopped", "vm_failed")]}
        rows += vm_rows(stage, events)
    out.mkdir(parents=True, exist_ok=True)
    with (out / "vms.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, FIELDS, lineterminator="\n"); w.writeheader(); w.writerows(rows)
    (out / "sources.json").write_text(json.dumps(sources, indent=1, ensure_ascii=False) + "\n")
    (out / "summary.md").write_text(summary(rows))
    print(summary(rows))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
