"""Fill the generated blocks of docs/research/srn-lifecycle-model.md from results/ and draw results/lifecycle.png.

A block is everything between `<!-- srn:NAME -->` and `<!-- /srn -->`. Prose outside the blocks is written by hand.
"""
import csv
import json
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent
DOC = HERE.parents[3] / "docs/research/srn-lifecycle-model.md"
ARM = {"layer": "레이어", "golden": "골든", "docker-layer": "Docker 레이어 변환", "golden-patch": "골든, 복제 후 수정", "golden-fresh": "골든, 매번 새로 빌드"}
CHANGE = {"initial": "처음 4개 만들기", "change_model": "모델 1개 변경", "change_common": "공통 라이브러리 변경"}
STEP = {"build-layer": "레이어 빌드", "build-golden": "골든 빌드", "upload": "Glance 업로드", "build-docker-layer": "Docker 레이어 변환",
        "build-base": "공통 레이어 빌드", "build-variant": "모델 레이어 빌드", "patch-model": "골든 복제본에서 모델 교체", "patch-common": "골든 복제본에서 라이브러리 교체"}
POLICY = {"one attempt": "1회만 시도", "two attempts, retry at once (used)": "**실패하면 바로 1회 재시도 (현재)**",
          "two attempts, start and retry only when calm": "지연이 없을 때만 시작·재시도, 최대 2회", "three attempts, start and retry only when calm": "같은 방식, 최대 3회",
          "five attempts, start and retry only when calm": "같은 방식, 최대 5회", "one attempt, upload twice as fast": "1회만 시도, 업로드가 두 배 빠를 때"}


def table(head, rows):
    return "\n".join(["| " + " | ".join(head) + " |", "|---|" + "---:|" * (len(head) - 1), *("| " + " | ".join(map(str, r)) + " |" for r in rows)])


def pct(x):
    return f"{100 * x:.0f}%"


def blocks(d, s, spans):
    c = s["ceph"]
    yield "ceph", table(["Ceph", "값"], [["관측", f"{c['hours']:.1f}시간, {c['samples']:,}회"], ["지연", f"{c['stalls']}번, 평균 {c['mean_stall_s']:.0f}초"],
                                       ["정상 구간", f"평균 {c['mean_ok_s'] / 60:.0f}분"], ["정상 상태 확률", f"{pct(c['availability'])} (95% 범위 {pct(c['availability_ci95'][0])}–{pct(c['availability_ci95'][1])})"],
                                       ["지연 중 속도 배율 φ", f"{c['phi']:.3f}"], ["업로드 실패", f"지연 {1 / d['hazard_per_stalled_s']['upload']:.0f}초마다 1번꼴 (실패 {d['evidence']['failures']['upload']}건)"],
                                       ["빌드 실패", f"지연 {1 / d['hazard_per_stalled_s']['build']:.0f}초마다 1번꼴 (실패 {d['evidence']['failures']['build']}건)"]])
    yield "steps", table(["작업", "지연 없이 끝난 횟수", "평균, 초", "변동계수"], [[STEP[k], v["n"], f"{v['mean_s']:.0f}", f"{v['cv']:.2f}"] for k, v in d["steps"].items()])
    yield "empty", table(["경로", "성공 (실측)", "성공률 (SRN)", "산출물까지, 초: 실측 평균 / SRN", "VM 4대 연산까지, 초: 실측 평균 (중앙값) / SRN"], [
        [ARM[r["arm"]], f"{r['ok']}/{r['runs']} ({pct(r['ok_ci95'][0])}–{pct(r['ok_ci95'][1])})", pct(r["srn_success"]), f"{r['measured_prepare_s']:.0f} / {r['srn_prepare_s']:.0f}",
         f"{r['measured_total_s']:.0f} ({r['measured_total_median_s']:.0f}) / " + (f"{r['srn_total_s']:.0f}" if "srn_total_s" in r else "계산 안 함")] for r in d["empty_cache"]])
    yield "deploy", table(["방식", "동시 VM", "배치 수", "실측 평균 (범위), 초", "SRN 지연 없음, 초 (오차)", "SRN 지연 포함, 초", "SRN 95백분위, 초", "빌드부터 연산까지 (SRN), 초"], [
        [ARM[r["path"]], r["vms"], r["batches"], f"{float(r['measured_s']):.0f} ({float(r['measured_min']):.0f}–{float(r['measured_max']):.0f})",
         f"{float(r['srn_no_stall_s']):.0f} ({100 * (float(r['srn_no_stall_s']) / float(r['measured_s']) - 1):+.0f}%)", f"{float(r['srn_s']):.0f}", f"{float(r['srn_p95_s']):.0f}",
         f"{next(x['total_s'] for x in d['build_to_run'] if (x['path'], str(x['vms'])) == (r['path'], r['vms'])):,.0f}"] for r in spans if r["measured_s"]])
    yield "execution", table(["경로", "VM 수", "ACTIVE까지", "부팅", "레이어 검증·조립", "프로그램 전체", "그중 행렬 연산"], [
        [ARM[r["arm"]], r["vms"], *(f"{r[k]:.1f}" for k in ("active_s", "boot_s", "prepare_s", "program_s")), f"{r['matmul_s']:.2f}"] for r in d["execution_4_vms"]])
    yield "policy", table(["업로드 정책", "성공률", "성공했을 때 평균 시간, 초"], [[POLICY[r["policy"]], pct(r["success"]) if r["success"] < .995 else f"{100 * r['success']:.1f}%", f"{r['mean_s']:,.0f}"] for r in d["upload_policy"]])
    yield "changes", table(["상황", "방식", "실측 중앙값 / 평균, 초", "SRN, 초", "새 저장량, MiB", "새 이미지를 모두 Glance에 올릴 때: 초 (전부 성공할 확률)"], [
        [CHANGE[r["change"]], ARM[r["arm"]], f"{r['measured_median_s']:.0f} / {r['measured_mean_s']:.0f}", f"{r['srn_s']:.0f}", f"{r['new_mib']:,.0f}",
         f"{r['with_upload_s']:,.0f} ({pct(r['with_upload_success'])})" if "with_upload_s" in r else "올릴 필요 없음"] for r in d["changes"]])
    yield "upkeep", table(["가정한 변경 빈도", "방식", "낡은 변형이 있는 시간, 분/일", "새 저장량, GiB/일"], [
        [f"공통 {'주 1회' if r['common_per_day'] < 1 else '하루 ' + str(r['common_per_day']) + '회'}, 모델 하루 {r['models_per_day']}회", ARM[r["arm"]], f"{r['stale_min_per_day']:.0f}", f"{r['new_gib_per_day']:.1f}"] for r in d["upkeep"]])


def figure(d):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    fig, (a, b) = plt.subplots(1, 2, figsize=(9.6, 3.8))
    for shift, (p, color) in zip((-.2, .2), (("golden", "#b8860b"), ("layer", "#1f6f8b")), strict=True):
        g = [r for r in d["build_to_run"] if r["path"] == p]
        x = [i + shift for i in range(len(g))]
        a.bar(x, [r["prepare_s"] for r in g], .38, color=color, alpha=.45, label=f"{p}: build and publish")
        a.bar(x, [r["deploy_s"] for r in g], .38, bottom=[r["prepare_s"] for r in g], color=color, label=f"{p}: deploy and compute")
    a.set_xticks(range(len(g)), [r["vms"] for r in g])
    a.set(xlabel="VMs deployed at once", ylabel="mean seconds from an empty cache (SRN)")
    a.legend(fontsize=7)
    names = ("1 try", "2 tries,\nat once\n(used)", "2 tries,\nwhen calm", "3 tries,\nwhen calm", "5 tries,\nwhen calm")
    y = [100 * r["success"] for r in d["upload_policy"][:5]]
    b.bar(names, y, color=["#999", "#b8860b", "#6aa584", "#6aa584", "#6aa584"])
    for i, v in enumerate(y):
        b.text(i, v + 1, f"{v:.0f}%" if v < 99.5 else f"{v:.1f}%", ha="center", fontsize=8)
    b.set(ylim=(0, 110), ylabel="golden upload succeeds (SRN, %)")
    b.tick_params(axis="x", labelsize=7)
    fig.tight_layout()
    fig.savefig(HERE / "results/lifecycle.png", dpi=150)


def main():
    d, s = (json.loads((HERE / "results" / f"{n}.json").read_text()) for n in ("lifecycle", "summary"))
    with (HERE / "results/makespan.csv").open() as f:
        spans = list(csv.DictReader(f))
    text = DOC.read_text()
    for name, body in blocks(d, s, spans):
        text, n = re.subn(rf"(<!-- srn:{name} -->\n).*?(<!-- /srn -->)", lambda m, body=body: f"{m[1]}{body}\n{m[2]}", text, flags=re.S)
        assert n == 1, name
    DOC.write_text(text)
    figure(d)


if __name__ == "__main__":
    main()
