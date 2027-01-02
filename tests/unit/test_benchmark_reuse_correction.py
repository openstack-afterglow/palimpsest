"""The December 2026 change-cost times without the deletion of builder boot disks."""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/benchmarks"
DATA = SCRIPTS / "cost_model_data"
sys.path.append(str(SCRIPTS))

import reuse_correction as fix  # noqa: E402

MEASURED, BUILDS = fix.read(DATA / "reuse-2026-12.csv"), fix.read(DATA / "reuse-builds-2026-12.csv")
STAGES = ("initial", "change_model", "change_common")


def test_the_committed_table_follows_from_the_measured_one():
    rows = fix.read(DATA / "reuse-2026-12-corrected.csv")
    assert rows == fix.correct(MEASURED, BUILDS) and len(rows) == len(MEASURED) == 41
    kept = ("rep", "path", "stage", "builds", "new_allocated_mib", "verified_vms")
    assert [[r[k] for k in kept] for r in rows] == [[r[k] for k in kept] for r in MEASURED]


def test_medians_ranges_and_runs():
    found = {k: tuple(round(x) for x in v) for k, v in fix.summary(fix.correct(MEASURED, BUILDS)).items()}
    assert [found[s, "layer"] for s in STAGES] == [(696, 609, 1425, 5), (120, 102, 204, 5), (156, 142, 214, 4)]
    assert [found[s, "golden-patch"] for s in STAGES] == [(453, 444, 1008, 5), (100, 92, 147, 5), (520, 484, 573, 5)]
    assert [found[s, "golden-fresh"] for s in STAGES] == [(975, 629, 1367, 4), (166, 156, 187, 4), (672, 634, 689, 4)]


def test_the_order_within_every_repetition_is_unchanged():
    rows = fix.correct(MEASURED, BUILDS)
    for table in (MEASURED, rows):
        assert [fix.wins(table, s, "layer", "golden-patch") for s in STAGES] == [(0, 5), (2, 5), (4, 4)]
        assert [fix.wins(table, s, "layer", "golden-fresh") for s in STAGES] == [(3, 4), (3, 4), (4, 4)]


def test_a_long_deletion_is_removed_and_a_long_build_stays():
    rows = {(r["rep"], r["path"], r["stage"]): r for r in fix.correct(MEASURED, BUILDS)}
    assert rows["2", "layer", "initial"]["ready_s"] == "695.6" and rows["2", "layer", "initial"]["removed_s"] == "381.0"
    assert rows["4", "layer", "initial"]["ready_s"] == "1425.1" and rows["4", "layer", "initial"]["removed_s"] == "16.2"


@pytest.mark.parametrize(
    ("builds", "why"),
    [
        (BUILDS[1:], "4 usable build times for 5 builds"),
        ([{**BUILDS[0], "seconds": "nan"}, *BUILDS[1:]], "usable build times"),
        ([{**BUILDS[0], "seconds": "9999"}, *BUILDS[1:]], "longer than the stage"),
        ([*BUILDS, {**BUILDS[0], "rep": "9"}], "without a stage"),
    ],
)
def test_builds_that_do_not_match_are_refused(builds, why):
    with pytest.raises(SystemExit, match=why):
        fix.correct(MEASURED, builds)


def test_extract_reads_the_build_times_and_nothing_is_overwritten(tmp_path):
    build = {"artifact": "base", "seconds": 1.23456}
    stage = {"event": "stage_result", "rep": 0, "arm": "layer", "stage": "initial", "builds": [build]}
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(json.dumps({"event": "begin"}) + "\n" + json.dumps(stage) + "\n")
    out = ["extract", str(ledger), "--output", str(tmp_path / "builds.csv")]
    assert fix.main(out) == 0
    assert (
        tmp_path / "builds.csv"
    ).read_text() == "rep,path,stage,build,artifact,seconds\n0,layer,initial,0,base,1.235\n"
    with pytest.raises(FileExistsError):
        fix.main(out)
