#!/usr/bin/env python3
"""Take the deletion of builder boot disks out of the December 2026 change-cost times.

The runner read the stage clock after it had deleted the boot disk of every builder, so `ready_s` holds one deletion
wait per build. The time of each build was read before that deletion. `extract` copies those build times from the
private ledger to a table, and `correct` writes a corrected table next to the measured one, which is never changed:

    ready_s     sum of the build times of the stage (the builds ran one after another)
    removed_s   measured ready_s minus that sum: waiting for boot disks to disappear
    verified_s  measured verified_s minus removed_s, because the same wait came before the test VMs

Deleting the builder *server* stays in the build time: its disk can only be handed over after the server is gone.
"""

import argparse
import csv
import json
import math
import statistics
import sys
from pathlib import Path

KEY = ("rep", "path", "stage")
BUILDS = (*KEY, "build", "artifact", "seconds")
ROUNDING_S = 0.11  # the measured table keeps one decimal


def extract(ledger):
    rows = []
    for line in ledger.read_text().splitlines():
        row = json.loads(line)
        if row["event"] == "stage_result":
            for n, build in enumerate(row["builds"]):
                place = {"rep": row["rep"], "path": row["arm"], "stage": row["stage"]}
                rows.append({**place, "build": n, "artifact": build["artifact"], "seconds": round(build["seconds"], 3)})
    return rows


def correct(measured, builds):
    """Corrected copies of the measured rows. A stage whose builds do not match is refused, never estimated."""
    times = {}
    for row in builds:
        times.setdefault(tuple(str(row[k]) for k in KEY), []).append(float(row["seconds"]))
    rows = []
    for row in measured:
        key = tuple(row[k] for k in KEY)
        found = times.pop(key, [])
        if len(found) != int(row["builds"]) or not all(math.isfinite(s) and s > 0 for s in found):
            raise SystemExit(f"{key}: {len(found)} usable build times for {row['builds']} builds")
        ready = sum(found)
        removed = float(row["ready_s"]) - ready
        if removed < -ROUNDING_S:
            raise SystemExit(f"{key}: the builds take longer than the stage")
        new = {"ready_s": ready, "verified_s": float(row["verified_s"]) - removed, "removed_s": removed}
        rows.append({**row, **{k: f"{v:.1f}" for k, v in new.items()}})
    if times:
        raise SystemExit(f"build times without a stage: {sorted(times)}")
    return rows


def summary(rows):
    """{(stage, path): (median, smallest, largest, runs)} of ready_s."""
    groups = {}
    for row in rows:
        groups.setdefault((row["stage"], row["path"]), []).append(float(row["ready_s"]))
    return {key: (statistics.median(v), min(v), max(v), len(v)) for key, v in groups.items()}


def wins(rows, stage, one, other):
    """(repetitions in which `one` was ready first, repetitions that have both)."""
    times = {(r["rep"], r["path"]): float(r["ready_s"]) for r in rows if r["stage"] == stage}
    pairs = [(t, times[rep, other]) for (rep, path), t in times.items() if path == one and (rep, other) in times]
    return sum(a < b for a, b in pairs), len(pairs)


def read(path):
    with path.open(newline="") as stream:
        return list(csv.DictReader(stream))


def write(path, rows, columns):
    with path.open("x", newline="") as stream:  # an existing table is never overwritten
        writer = csv.DictWriter(stream, columns, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="mode", required=True)
    one = sub.add_parser("extract")
    one.add_argument("ledger", type=Path)
    two = sub.add_parser("correct")
    two.add_argument("measured", type=Path)
    two.add_argument("builds", type=Path)
    for p in (one, two):
        p.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if args.mode == "extract":
        write(args.output, extract(args.ledger), BUILDS)
        return 0
    measured = read(args.measured)
    rows = correct(measured, read(args.builds))
    write(args.output, rows, [*measured[0], "removed_s"])
    for (stage, path), (middle, low, high, n) in summary(rows).items():
        print(f"{stage:14} {path:13} n={n} median {middle:7.1f} range {low:.1f}-{high:.1f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
