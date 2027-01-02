"""Tables of a finished `cold` campaign: stage medians, paired differences and an exact sign test."""

import json
import math
import statistics
from itertools import combinations

STAGES = ("built_s", "publish_s", "deploy_s", "all_computed_s")
MAX_GAP_S = 120  # longest time without a storage sample
SAME = ("guest_sha256", "workload_sha256", "settings_sha256")  # must not differ between the runs of one campaign


def lines(path):
    """A killed run can leave a half-written last line."""
    text = path.read_text().splitlines() if path.exists() else []
    rows = []
    for n, line in enumerate(text, 1):
        try:
            rows.append(json.loads(line))
        except ValueError:
            if n < len(text):
                raise
    return rows


def disturbed(samples, begin, end):
    """Slow operations, a down OSD, a placement group that is not active+clean, or no sample for two minutes."""
    during = [s for s in samples if begin <= s["time"] <= end]
    times = [begin, *(s["time"] for s in during), end]
    if any(b - a > MAX_GAP_S for a, b in zip(times, times[1:], strict=False)):
        return True
    for s in during:
        if "error" in s or {"SLOW_OPS", "OSD_DOWN"} & set(s["checks"]):
            return True
        if any(not state.startswith("active+clean") or "laggy" in state for state in s["pgs"]):
            return True
    return False


def proven(arm, events):
    """Did every VM boot or mount a clone of what this arm published, according to RBD?"""
    published = next((e for e in events if e["event"] == "published"), {})
    parents = {e["volume"]: "".join(map(str, e["parent"].values())) for e in events if e["event"] == "clone"}
    source = published.get("image") if arm == "golden" else published.get("snapshot")
    disk = 1 if arm in ("layer", "docker-layer") else 0
    vms = [e["volumes"] for e in events if e["event"] == "consumer_valid"]
    return bool(source and vms) and all(source in parents.get(volumes[disk], "") for volumes in vms)


def read(directory):
    """(begin event, {repetition: {arm: row}}, repetitions that were cut off)"""
    samples, events = lines(directory / "storage.jsonl"), lines(directory / "ledger.jsonl")
    if not events or events[0].get("mode") not in ("cold", "gpu"):
        raise SystemExit(f"{directory} is not a `cold` or `gpu` run")
    arms, reps, begun, of_arm, cut = events[0]["inputs"]["arms"], {}, {}, {}, set()
    for event in events:
        key = event.get("id") or str(event.get("key", "")).rpartition("-")[0]
        of_arm.setdefault(key, []).append(event)
        if event["event"] == "arm_start":
            begun[key] = event["time_ns"] / 1e9
            reps.setdefault(event["rep"], {})
        elif event["event"] == "arm_skipped":
            reps.setdefault(event["rep"], {})[event["arm"]] = {**event, "failed": "skipped", "disturbed": False}
        elif event["event"] == "arm_result":
            row = {k: event.get(k) for k in ("rep", "arm", "failed", "interrupted", "built_s", "all_computed_s")}
            if not event["failed"]:
                ready = event["artifact_ready_s"]
                row.update(publish_s=ready - event.get("built_s", ready), deploy_s=event["all_computed_s"] - ready)
            row["disturbed"] = disturbed(samples, begun[key], event["time_ns"] / 1e9)
            reps[event["rep"]][event["arm"]] = row
            if event["failed"] and event["interrupted"]:
                cut.add(event["rep"])
    for rep, rows in reps.items():
        for arm, row in rows.items():
            row["proven"] = proven(arm, of_arm.get(f"c{rep}-{arm}", []))
        if set(rows) != set(arms):
            cut.add(rep)
    return events[0], reps, cut


def collect(directories):
    """Repetitions count whole. One that was cut off is dropped, and the run that repeated it counts instead."""
    chosen, notes, first = {}, [], None
    for directory in directories:
        begin, reps, cut = read(directory)
        first = first or begin
        for name in SAME:
            if begin[name] != first[name]:
                raise SystemExit(f"{directory}: {name} differs from the first run")
        if any(begin["inputs"].get(k) != first["inputs"].get(k) for k in ("arms", "vms")):
            raise SystemExit(f"{directory}: arms or number of VMs differ from the first run")
        if begin["source_sha256"] != first["source_sha256"]:
            notes.append(f"Note: {directory.name} ran a different version of the runner.")
        for rep, rows in reps.items():
            if rep in cut:
                notes.append(
                    f"Not used: repetition {rep} of {directory.name} was cut off after {len(rows)} arm results."
                )
                for arm, row in rows.items():
                    if row["failed"] and not row.get("interrupted"):
                        notes.append(f"It contained a real failure: {arm}, {row['failed']}")
            elif rep in chosen:
                raise SystemExit(f"repetition {rep} is complete in two runs")
            else:
                chosen[rep] = rows
    return first["inputs"]["arms"], [row for rows in chosen.values() for row in rows.values()], notes


def sign_test(differences):
    """Two-sided exact p value; ties are left out."""
    wins, losses = sum(d < 0 for d in differences), sum(d > 0 for d in differences)
    n = wins + losses
    return min(1.0, 2 * sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n) if n else 1.0


def tables(names, rows):
    good = [r for r in rows if not r["failed"]]
    out = [f"| arm | finished | clones proven | {' | '.join(STAGES)} | range |", "|---" * (len(STAGES) + 4) + "|"]
    for name in names:
        mine = [r for r in good if r["arm"] == name]
        cells = []
        for stage in STAGES:
            values = [r[stage] for r in mine if r.get(stage) is not None]
            cells.append(f"{statistics.median(values):.1f}" if values else "-")
        total = [r["all_computed_s"] for r in mine]
        spread = f"{min(total):.1f} to {max(total):.1f}" if total else "-"
        asked, sure = sum(r["arm"] == name for r in rows), sum(r["proven"] for r in mine)
        clones = "-" if name in ("docker-pull", "direct") else f"{sure}/{len(mine)}"  # those arms publish nothing
        out.append(f"| {name} | {len(mine)}/{asked} | {clones} | {' | '.join(cells)} | {spread} |")
    out += ["", "| pair (a - b) | repetitions | median difference | range | a faster | sign test p |", "|---" * 6 + "|"]
    for a, b in combinations(names, 2):
        time = {(r["rep"], r["arm"]): r["all_computed_s"] for r in good}
        diff = [time[rep, a] - time[rep, b] for rep, arm in time if arm == a and (rep, b) in time]
        if diff:
            middle, spread = f"{statistics.median(diff):+.1f}", f"{min(diff):+.1f} to {max(diff):+.1f}"
            faster = f"{sum(d < 0 for d in diff)}/{len(diff)}"
            out.append(f"| {a} - {b} | {len(diff)} | {middle} | {spread} | {faster} | {sign_test(diff):.4f} |")
    return "\n".join(out)


def render(directories):
    names, rows, notes = collect(directories)
    calm = [r for r in rows if not r["disturbed"]]
    parts = [
        *notes,
        f"All {len(rows)} arms (seconds, medians)",
        tables(names, rows),
        f"Without the {len(rows) - len(calm)} arms that met a storage problem",
        tables(names, calm),
    ]
    return "\n\n".join(parts)
