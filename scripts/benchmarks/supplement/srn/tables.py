"""Print the Markdown tables of docs/research/srn-deployment-model.md from results/."""
import csv
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent / "results"
KO = {"golden": "골든", "layer": "레이어"}


def rows(name):
    with (ROOT / name).open() as f:
        return list(csv.DictReader(f))


def num(r, k):
    return f"{float(r[k]):.0f}" if r[k] else ""


def main():
    print("| 방식 | 동시 VM | 배치 수 | 실측 평균 (범위), 초 | SRN 지연 없음, 초 (오차) | SRN 지연 포함, 초 | SRN 95백분위, 초 | 볼륨 / Nova / 게스트, 초 |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows("makespan.csv"):
        real = f"{num(r, 'measured_s')} ({num(r, 'measured_min')}–{num(r, 'measured_max')})" if r["measured_s"] else "없음"
        err = f" ({100 * (float(r['srn_no_stall_s']) / float(r['measured_s']) - 1):+.0f}%)" if r["measured_s"] else ""
        print(f"| {KO[r['path']]} | {r['vms']} | {r['batches']} | {real} | {num(r, 'srn_no_stall_s')}{err} | {num(r, 'srn_s')} | {num(r, 'srn_p95_s')} "
              f"| {num(r, 'volume_s')} / {num(r, 'nova_s')} / {num(r, 'guest_s')} |")
    print("\n| 바꾼 값 | 골든 4대 | 골든 20대 | 레이어 4대 | 레이어 20대 |\n|---|---:|---:|---:|---:|")
    cells = {(r["change"], r["path"], r["vms"]): f"{float(r['change_pct']):+.0f}%" for r in rows("sensitivity.csv")}
    for change in dict.fromkeys(k[0] for k in cells):
        if change != "base":
            print("| " + " | ".join([change, *(cells[change, p, n] for p in KO for n in ("4", "20"))]) + " |")
    s = json.loads((ROOT / "summary.json").read_text())
    print()
    for p in KO:
        t = s[p]["theta"]
        ranges = [f"{t[k]:.2f} ({a:.2f}–{b:.2f})" for k, (a, b) in zip(t, s[p]["bootstrap_range"], strict=True)]
        print("| " + " | ".join([KO[p], s[p]["guest_law"], *ranges]) + " |")


if __name__ == "__main__":
    main()
