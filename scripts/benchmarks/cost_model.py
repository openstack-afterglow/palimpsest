#!/usr/bin/env python3
"""Predict golden-image and layer times from measured stage medians, then compare them with a new measurement.

    total = builds waited for x build time + publications x publish time + deploy time for the VMs

`predict` writes the predictions and the SHA-256 of every input; commit that file before the new experiment starts.
`compare` refuses a measurement file that was an input of the prediction. Standard library only; nothing uses a cloud.
"""

import argparse
import csv
import hashlib
import json
import math
import statistics
import sys
from pathlib import Path

SCHEMA = "palimpsest.benchmark-cost-model.v1"
LAYER, GOLDENS = "layer", ("golden-patch", "golden-fresh")
SNAPSHOT = "snapshot-golden"
REUSE = {"rep", "path", "stage", "builds", "ready_s"}
COLD = {"rep", "path", "ok", "built_s", "artifact_ready_s", "all_computed_s"}


def number(row, name, path):
    try:
        value = float(row[name])
    except (TypeError, ValueError):
        value = math.nan
    if not math.isfinite(value) or value < 0:
        raise SystemExit(f"{path}: {name} is not a time or count in {row}")
    return value


def load(path, columns):
    with path.open(newline="") as stream:
        reader = csv.DictReader(stream)
        if missing := columns - set(reader.fieldnames or ()):
            raise SystemExit(f"{path}: missing columns {sorted(missing)}")
        rows = list(reader)
    keys = [(r["rep"], r["path"], r.get("stage") if "ready_s" in columns else None, r.get("jobs") or "1") for r in rows]
    if len(set(keys)) != len(keys):
        raise SystemExit(f"{path}: the same repetition appears twice")
    return rows


def reuse_times(path):
    """{(stage, path, parallel builds): ([seconds], builds)}; an unfinished stage has no row in this table."""
    times, builds = {}, {}
    for row in load(path, REUSE):
        key = row["stage"], row["path"], int(number({"jobs": row.get("jobs") or 1}, "jobs", path))
        times.setdefault(key, []).append(number(row, "ready_s", path))
        if builds.setdefault(key, int(number(row, "builds", path))) != int(row["builds"]):
            raise SystemExit(f"{path}: the number of builds of {key} changes between repetitions")
    return {key: (values, builds[key]) for key, values in times.items()}


def cold_times(path):
    """{path: {part: [seconds]}} of the runs in which every VM finished."""
    found = {}
    for row in load(path, COLD):
        if row["ok"] != "1":
            continue
        built, ready, done = (number(row, k, path) for k in ("built_s", "artifact_ready_s", "all_computed_s"))
        if not built <= ready <= done:
            raise SystemExit(f"{path}: times of {row['path']} repetition {row['rep']} are out of order")
        parts = {"build": built, "publish": ready - built, "deploy": done - ready, "total": done}
        for part, seconds in parts.items():
            found.setdefault(row["path"], {}).setdefault(part, []).append(seconds)
    return found


def serial_builds(builds, jobs):
    """How many build times pass when `jobs` independent builds run together and do not slow each other down."""
    return math.ceil(builds / jobs)


def break_even(extra, saving):
    """Common changes after which the layer is ahead: 0 if it leads from the first build, None if it never does."""
    if extra < 0:
        return 0
    return math.floor(extra / saving) + 1 if saving > 0 else None


def predict_reuse(path, jobs):
    times = reuse_times(path)
    middle = {key: statistics.median(values) for key, (values, _) in times.items()}
    rows, decisions = {}, {}
    for (stage, name, had), (values, builds) in times.items():
        if had != 1:
            raise SystemExit(f"{path}: predictions need builds that were measured one at a time")
        # Only the common change consists of independent builds; the first stage has builds that wait for a parent.
        for parallel in {1, jobs} if stage == "change_common" else {1}:
            seconds = serial_builds(builds, parallel) * middle[stage, name, 1] / builds
            rows[f"{stage}/{name}/jobs={parallel}"] = {"predicted_s": round(seconds, 1), "from_runs": len(values)}
    for golden in GOLDENS:
        needed = [(s, p, 1) for s in ("initial", "change_common") for p in (LAYER, golden)]
        if not all(key in middle for key in needed):
            continue
        extra = middle["initial", LAYER, 1] - middle["initial", golden, 1]
        for parallel in sorted({1, jobs}):
            change = {p: rows[f"change_common/{p}/jobs={parallel}"]["predicted_s"] for p in (LAYER, golden)}
            saving = change[golden] - change[LAYER]
            decisions[f"{LAYER} against {golden}, change builds {parallel} at a time"] = {
                "layer_extra_first_s": round(extra, 1),
                "layer_saving_per_change_s": round(saving, 1),
                "changes_until_layer_wins": break_even(extra, saving),
            }
    return rows, decisions


def predict_cold(path):
    parts = {
        name: {k: statistics.median(v) for k, v in found.items()} | {"runs": len(found["total"])}
        for name, found in cold_times(path).items()
    }
    rows = {}
    for name, p in parts.items():
        total = p["build"] + p["publish"] + p["deploy"]
        rows[f"cold/{name}"] = {"predicted_s": round(total, 1), "from_runs": p["runs"]}
    if "golden" in parts and LAYER in parts:
        golden, layer = parts["golden"], parts[LAYER]
        rows[f"cold/{SNAPSHOT}"] = {
            "predicted_s": round(golden["build"] + layer["publish"] + golden["deploy"], 1),
            "from_runs": golden["runs"],
            "assumption": "golden build and deploy, published as quickly as the snapshot of a layer",
        }
    return rows


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def predict(reuse, cold, jobs=4, note=None):
    if reuse is None and cold is None:
        raise SystemExit("give --reuse, --cold or both")
    if jobs < 1:
        raise SystemExit("--jobs must be at least 1")
    rows, decisions = predict_reuse(reuse, jobs) if reuse else ({}, {})
    if cold:
        rows |= predict_cold(cold)
    inputs = [{"file": p.name, "sha256": digest(p)} for p in (reuse, cold) if p]
    result = {"schema": SCHEMA, "inputs": inputs, "predictions": dict(sorted(rows.items())), "break_even": decisions}
    return result | ({"note": note} if note else {})


def compare(prediction, reuse, cold):
    if prediction.get("schema") != SCHEMA:
        raise SystemExit(f"not a prediction of this tool: schema {prediction.get('schema')!r}")
    files = [p for p in (reuse, cold) if p]
    if not files:
        raise SystemExit("give --reuse, --cold or both")
    used = {row["sha256"] for row in prediction["inputs"]}
    for path in files:
        if digest(path) in used:
            raise SystemExit(f"{path} was an input of the prediction; it cannot also test it")
    measured = {}
    if reuse:
        measured |= {f"{s}/{p}/jobs={j}": values for (s, p, j), (values, _) in reuse_times(reuse).items()}
    if cold:
        measured |= {f"cold/{name}": found["total"] for name, found in cold_times(cold).items()}
    out = ["Predicted from: " + ", ".join(f"{r['file']} ({r['sha256'][:12]})" for r in prediction["inputs"])]
    out += ["Measured in: " + ", ".join(f"{p.name} ({digest(p)[:12]})" for p in files), ""]
    out += ["| case | predicted s | measured s (median) | runs | range | error s | error % |", "|---" * 7 + "|"]
    for key in sorted(set(prediction["predictions"]) | set(measured)):
        guess, values = prediction["predictions"].get(key, {}).get("predicted_s"), measured.get(key)
        if values is None:
            out.append(f"| {key} | {guess:.1f} | not measured | 0 | - | - | - |")
            continue
        middle, spread = statistics.median(values), f"{min(values):.1f} to {max(values):.1f}"
        if guess is None:
            out.append(f"| {key} | not predicted | {middle:.1f} | {len(values)} | {spread} | - | - |")
            continue
        error = guess - middle
        share = f"{100 * error / middle:+.1f}" if middle else "-"
        out.append(f"| {key} | {guess:.1f} | {middle:.1f} | {len(values)} | {spread} | {error:+.1f} | {share} |")
    return "\n".join(out)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("predict", "compare"):
        command = sub.add_parser(mode)
        command.add_argument("--reuse", type=Path, help="CSV of the change-cost experiment")
        command.add_argument("--cold", type=Path, help="CSV of the from-nothing experiment")
        if mode == "predict":
            command.add_argument("--jobs", type=int, default=4, help="builds that the new experiment runs together")
            command.add_argument("--note", help="where the inputs come from and what they do not show")
            command.add_argument("--output", type=Path, required=True, help="new JSON file; never overwritten")
        else:
            command.add_argument("prediction", type=Path)
    args = parser.parse_args(argv)
    if args.mode == "compare":
        print(compare(json.loads(args.prediction.read_text()), args.reuse, args.cold))
        return 0
    result = predict(args.reuse, args.cold, args.jobs, args.note)
    with args.output.open("x") as stream:
        stream.write(json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(result["break_even"], indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
