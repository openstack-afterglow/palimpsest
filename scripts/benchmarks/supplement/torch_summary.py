"""Check a complete campaign; report observed endpoints, never guest wall time deltas."""

import json
import statistics
import sys
from pathlib import Path


def check(path):
    rows = [json.loads(line) for line in (path / "ledger.jsonl").read_text().splitlines()]
    if rows[-1]["event"] != "clean" or len({r["marker"] for r in rows}) != 1:
        raise ValueError("not clean or mixed identity")
    for new, deleted in [("server", "delete-server"), ("volume", "delete-volume"), ("upload", "delete-image")]:
        created = [r["id"] for r in rows if r["event"] == new]
        if sorted(created) != sorted(r["id"] for r in rows if r["event"] == deleted) or len(set(created)) != len(
            created
        ):
            raise ValueError("lifecycle mismatch")
    scenario = rows[0]["scenario"]
    cuda = scenario == "torch-cuda"
    expected = [f"{arm}-{i}" for i in range(5) for arm in ("golden", "layer")[:: 1 if i % 2 == 0 else -1]]
    valid = {r["key"]: r for r in rows if r["event"] == "valid"}
    records = [r for r in rows if r["event"] == "guest" and r["arm"] != "builder"]
    if [r["key"] for r in records] != expected or list(valid) != expected or len({r["boot"] for r in records}) != 10:
        raise ValueError("incomplete or duplicate trials")
    (image,) = [r["id"] for r in rows if r["event"] == "upload"]
    clones = {r["key"]: r["parent"] for r in rows if r["event"] == "clone"}
    for row in records:
        key = row["key"]
        proof = row["proof"]
        parent = clones[key]
        if (
            not row["ok"]
            or not proof["success"]
            or proof["scenario"] != scenario
            or not parent["snapshot"]
            or parent["pool"] != "images"
        ):
            raise ValueError("invalid proof")
        if parent["image"] != (image if row["arm"] == "golden" else clones["gold"]["image"]):
            raise ValueError("parent mismatch")
        if row["arm"] == "layer" and row["writes"] != [0] * 4:
            raise ValueError("layer writes")
        if not (
            proof["tensor_device"] == ("cuda:0" if cuda else "cpu")
            and proof["checksum"] == 2147483648
            and proof["max_abs_error"] == 0
            and proof["checked_elements"] == 1048576
            and len(proof["iteration_seconds"]) == 10
        ):
            raise ValueError("numerical failure")
        if cuda and not (
            proof["cuda_available"] and proof["synchronization_count"] == 11 and "3060" in proof["device_name"]
        ):
            raise ValueError("GPU not proven")
        row["total_s"] = valid[key]["total_s"]
        row["matmul_ms"] = statistics.median(proof["iteration_seconds"]) * 1000
    print("### " + scenario + " · 5쌍, 각 방식 5개 새 VM")
    print("|지표|골든 중앙값|레이어 중앙값|대응 차이 중앙값(레이어−골든)|")
    print("|---|---|---|---|")
    for key, label in [
        ("total_s", "볼륨 요청부터 검증 회수 s"),
        ("observed_s", "Nova 요청부터 검증 회수 s"),
        ("active_s", "Nova ACTIVE s"),
        ("setup_s", "연결·검증 준비 s"),
        ("process_s", "Python 실행~결과 s"),
        ("matmul_ms", "행렬곱 1회 ms"),
    ]:
        a, b = ([r[key] for r in records if r["arm"] == arm] for arm in ["golden", "layer"])
        print(
            f"|{label}|{statistics.median(a):.3f}|{statistics.median(b):.3f}|{statistics.median(y - x for x, y in zip(a, b, strict=True)):+.3f}|"
        )
    print("\n|회차|골든 Nova→검증 s|레이어 Nova→검증 s|동일 host_id|")
    print("|---|---|---|---|")
    for i in range(5):
        a, b = sorted(records[2 * i : 2 * i + 2], key=lambda r: r["arm"])
        same = "예" if a["host"] and a["host"] == b["host"] else "아니오/미확인"
        print(f"|{i + 1}|{a['observed_s']:.3f}|{b['observed_s']:.3f}|{same}|")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
