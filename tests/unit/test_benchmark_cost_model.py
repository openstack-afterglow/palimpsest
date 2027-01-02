"""Cost model: the December 2026 tables give the published numbers, and a prediction is never tested on its own input."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/benchmarks"
DATA = SCRIPTS / "cost_model_data"
OLD_REUSE, OLD_COLD = DATA / "reuse-2026-12-corrected.csv", DATA / "cold-2026-12.csv"
spec = importlib.util.spec_from_file_location("benchmark_cost_model", SCRIPTS / "cost_model.py")
model = importlib.util.module_from_spec(spec)
spec.loader.exec_module(model)

REUSE = "rep,path,stage,builds,ready_s\n"
COLD = "rep,path,ok,built_s,artifact_ready_s,all_computed_s\n"


def table(tmp_path, text, name="new.csv"):
    path = tmp_path / name
    path.write_text(text)
    return path


def test_december_tables_give_the_corrected_numbers():
    result = model.predict(OLD_REUSE, OLD_COLD)
    seconds = {key: round(row["predicted_s"]) for key, row in result["predictions"].items()}
    assert (seconds["initial/layer/jobs=1"], seconds["initial/golden-patch/jobs=1"]) == (696, 453)
    assert (seconds["change_common/layer/jobs=1"], seconds["change_common/golden-patch/jobs=1"]) == (156, 520)
    serial = result["break_even"]["layer against golden-patch, change builds 1 at a time"]
    assert round(serial["layer_extra_first_s"]) == 243 and round(serial["layer_saving_per_change_s"]) == 364
    assert serial["changes_until_layer_wins"] == 1
    # Four golden builds together take the time of one, so the layer's advantage in time is gone.
    assert (seconds["change_common/layer/jobs=4"], seconds["change_common/golden-patch/jobs=4"]) == (156, 130)
    parallel = result["break_even"]["layer against golden-patch, change builds 4 at a time"]
    assert parallel["changes_until_layer_wins"] is None
    assert (seconds["cold/layer"], seconds["cold/snapshot-golden"]) == (289, 293)


def test_the_committed_prediction_follows_from_the_committed_tables():
    saved = json.loads((DATA / "prediction-2027-01.json").read_text())
    assert saved == model.predict(OLD_REUSE, OLD_COLD, note=saved["note"])


@pytest.mark.parametrize(
    ("extra", "saving", "changes"), [(271, 374, 1), (374, 374, 2), (800, 374, 3), (-5, -9, 0), (5, 0, None)]
)
def test_break_even(extra, saving, changes):
    assert model.break_even(extra, saving) == changes


@pytest.mark.parametrize(("builds", "jobs", "waits"), [(4, 1, 4), (4, 4, 1), (5, 4, 2), (1, 4, 1)])
def test_serial_builds(builds, jobs, waits):
    assert model.serial_builds(builds, jobs) == waits


def test_compare_shows_error_and_keeps_old_and_new_data_apart(tmp_path):
    prediction = model.predict(OLD_REUSE, OLD_COLD)
    reuse = table(
        tmp_path,
        "rep,path,stage,builds,jobs,ready_s\n0,layer,change_common,1,1,200\n1,layer,change_common,1,1,100\n"
        "0,golden-patch,change_common,4,4,266.5\n",
    )
    cold = table(tmp_path, COLD + "0,snapshot-golden,1,100,110,200\n1,snapshot-golden,0,,,\n0,other,1,1,2,3\n", "c.csv")
    text = model.compare(prediction, reuse, cold)
    assert "Predicted from: reuse-2026-12-corrected.csv" in text and "Measured in: new.csv" in text
    assert "| change_common/layer/jobs=1 | 155.6 | 150.0 | 2 | 100.0 to 200.0 | +5.6 | +3.7 |" in text
    assert "| change_common/golden-patch/jobs=4 | 129.9 | 266.5 | 1 |" in text and "| -51.3 |" in text
    assert "| cold/snapshot-golden | 292.7 | 200.0 | 1 |" in text  # the failed run has no time
    assert "| cold/other | not predicted | 3.0 |" in text and "| cold/layer | 289.3 | not measured |" in text


def test_a_prediction_is_not_tested_on_its_input(tmp_path):
    prediction = model.predict(OLD_REUSE, None)
    copy = table(tmp_path, OLD_REUSE.read_text())
    with pytest.raises(SystemExit, match="was an input"):
        model.compare(prediction, copy, None)
    with pytest.raises(SystemExit, match="not a prediction"):
        model.compare({"schema": "other"}, copy, None)


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ("rep,path\n0,layer\n", "missing columns"),
        (REUSE + "0,layer,initial,5,10\n0,layer,initial,5,11\n", "twice"),
        (REUSE + "0,layer,initial,5,nan\n", "not a time"),
        (REUSE + "0,layer,initial,5,\n", "not a time"),
        (REUSE + "0,layer,initial,5,10\n1,layer,initial,4,10\n", "number of builds"),
        ("rep,path,stage,builds,jobs,ready_s\n0,layer,change_common,1,4,10\n", "one at a time"),
    ],
)
def test_bad_tables_are_refused(tmp_path, text, why):
    with pytest.raises(SystemExit, match=why):
        model.predict(table(tmp_path, text), None)


def test_times_out_of_order_are_refused(tmp_path):
    with pytest.raises(SystemExit, match="out of order"):
        model.predict(None, table(tmp_path, COLD + "0,layer,1,10,5,20\n"))


def test_command_line_never_overwrites_a_prediction(tmp_path, capsys):
    out = tmp_path / "p.json"
    command = ["predict", "--reuse", str(OLD_REUSE), "--output", str(out)]
    assert model.main(command) == 0 and "changes_until_layer_wins" in capsys.readouterr().out
    with pytest.raises(FileExistsError):
        model.main(command)
    new = table(tmp_path, REUSE + "0,layer,initial,5,700\n")
    assert model.main(["compare", str(out), "--reuse", str(new)]) == 0 and "-4.4" in capsys.readouterr().out
