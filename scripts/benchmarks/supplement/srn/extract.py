"""Raw ledgers -> anonymous srn/inputs/*.csv. Usage: extract.py SUPPLEMENT_DIR OUT_DIR. Reads only; no cloud access.

Per VM: volume_s (Cinder; batch start -> last volume of the VM ready), nova_s (-> ACTIVE), guest_s (-> verified
computation). total_s is measured per VM; volume_s uses the batch_start ledger time as the common origin.
"""
import csv
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path

RUNS = ("stage4", "stage10", "stage20", "main5", "rounds10", "rounds10b", "rounds10c")
SLOW = {"SLOW_OPS", "MDS_SLOW_METADATA_IO", "PG_AVAILABILITY", "OSD_DOWN", "PG_DEGRADED"}
CEPH_TOOL_ERRORS = []  # ceph 상태 수집 실패 시각 목록 (보고용)


def rows(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def epoch(text):
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def write(path, table):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, list(table[0]), lineterminator="\n")
        w.writeheader()
        w.writerows(table)


def ceph(src):
    out = []
    for r in rows(src / "ceph-disk-state.jsonl"):
        if "pgs" not in r:  # 측정 도구 실패 행(error만 있음): Ceph 상태가 아니므로 제외하고 세기만 함
            CEPH_TOOL_ERRORS.append(r.get("t"))
            continue
        pgs = r["pgs"]
        laggy = sum(n for s, n in pgs.items() if "laggy" in s or "active" not in s)
        out.append({"t": epoch(r["t"]), "slow": int(bool(SLOW & set(r["checks"])) or laggy > 0), "laggy_pgs": laggy,
                    "read_mib_s": round(r["io"].get("read_bytes_sec", 0) / 2**20, 2),
                    "write_mib_s": round(r["io"].get("write_bytes_sec", 0) / 2**20, 2)})
    return out


def main(src, out):
    src, out = Path(src), Path(out)
    out.mkdir(exist_ok=True)
    state, hosts, vms, failures, cold, execution = ceph(src), {}, [], [], [], []
    for run in RUNS:
        begun, ready = {}, {}
        for r in rows(src / "b4-small-20261222" / run / "ledger.jsonl"):
            t, kind = r["time_ns"] / 1e9, r["event"]
            if kind == "batch_start":
                begun[r["id"]] = (t, r["c"], r["path"])
            elif kind == "volume" and "batch" in r:
                vm = r["key"].rsplit("-", 1)[0]
                ready[vm] = max(t, ready.get(vm, 0))
            elif kind == "valid":
                t0, c, path = begun[r["batch"]]
                req = r["request_ns"] / 1e9
                volume = max(0.0, ready[r["key"]] - req)
                window = [s["slow"] for s in state if req - 70 <= s["t"] <= req + r["total_s"]]
                vms.append({"run": run, "batch": r["batch"], "t0": round(t0 - state[0]["t"]), "path": path, "c": c, "host": hosts.setdefault(r["host"], f"h{len(hosts) + 1}"),
                            "volume_s": round(volume, 3), "nova_s": round(r["active_s"] - volume, 3),
                            "guest_s": round(r["total_s"] - r["active_s"], 3), "total_s": round(r["total_s"], 3),
                            "ceph_slow": round(statistics.mean(window), 3) if window else ""})
            elif kind in ("vm_failed", "batch_failed"):
                batch = r.get("batch") or r["id"]
                text = r.get("error") or " ".join(r.get("errors", []))
                cause = "control_api" if "identity" in text or "timed out" in text.lower() else "vm_or_guest"
                failures.append({"run": run, "batch": batch, "path": begun[batch][2], "c": begun[batch][1], "cause": cause, "error": text[:60]})
    for run in ("cold-pilot", "cold10", "cold10b"):
        for r in rows(src / "b4-small-20261222" / run / "ledger.jsonl"):
            if r["event"] == "consumer_valid":  # guest time split: boot = guest - setup - process
                phase, guest = r["phases"], r["total_s"] - r["active_s"]
                execution.append({"run": run, "arm": r["arm"], "active_s": round(r["active_s"], 2), "boot_s": round(guest - phase["setup"] - phase["process"], 2),
                                  "prepare_s": round(phase["setup"], 2), "program_s": round(phase["process"], 2), "matmul_s": round(r["compute_s"], 3)})
            elif r["event"] == "arm_result":
                cold.append({"run": run, "rep": r["rep"], "arm": r["arm"], "ok": r["ok"], "requested": r["requested"], "failed": int(bool(r["failed"])),
                             **{k: round(r[k], 1) if k in r else "" for k in ("built_s", "artifact_ready_s", "all_computed_s")}})
    start = state[0]["t"]
    for s in state:
        s["t"] = round(s["t"] - start)
    for name, table in (("vms", vms), ("failures", failures), ("cold", cold), ("execution", execution), ("ceph", state)):
        if table:
            write(out / f"{name}.csv", table)
        print(name, len(table))


if __name__ == "__main__":
    main(*sys.argv[1:])
