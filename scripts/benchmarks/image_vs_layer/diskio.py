"""Disk counters of the consumer VMs: checks what a guest reported and writes the tables of a `rounds` campaign.

The guest reads /proc/diskstats right before and right after the computation. The counters start at boot, so the second
reading covers everything the VM read and wrote until the computation was done, including the boot itself. They describe
the virtual disks inside the VM, not the physical disks of Ceph or its caches.
"""

import csv
import json
import statistics

COUNTERS = ("read_bytes", "write_bytes", "read_ios", "write_ios", "io_ms")
ROLES = ("boot", "layer")


def usage(report, roles):
    """({role: {"until_compute": {...}, "compute": {...}}}, None), or (None, why the counters cannot be used)."""
    if not isinstance(report, dict) or "before" not in report or "after" not in report:
        return None, (report or {}).get("error") or "the guest reported no counters"
    before, after = report["before"], report["after"]
    if not before.get("boot_id") or before["boot_id"] != after.get("boot_id"):
        return None, "the VM was rebooted between the readings"
    out = {}
    for role in roles:
        first, last = before["disks"].get(role), after["disks"].get(role)
        if not first or not last:
            return None, f"no counters for the {role} disk"
        if any(type(x.get(name)) is not int or x[name] < 0 for x in (first, last) for name in COUNTERS):
            return None, f"damaged counters of the {role} disk"
        if any(last[name] < first[name] for name in COUNTERS):
            return None, f"a counter of the {role} disk went backwards"
        out[role] = {
            "until_compute": {name: first[name] for name in COUNTERS},
            "compute": {name: last[name] - first[name] for name in COUNTERS},
        }
    return out, None


def total(io, name, role=None):
    """One counter from boot to the end of the computation, of one disk or of all disks of the VM."""
    return sum(part[name] for r, parts in io.items() if role in (None, r) for part in parts.values())


def read(directory):
    lines = (directory / "ledger.jsonl").read_text().splitlines()
    rows = []
    for n, line in enumerate(lines, 1):
        try:
            rows.append(json.loads(line))
        except ValueError:
            if n < len(lines):  # a killed run can leave a half-written last line
                raise
    if not rows or rows[0].get("mode") != "rounds":
        raise SystemExit(f"{directory} is not a `rounds` run")
    return rows


def collect(directories):
    """(one row per batch, one row per VM). A VM without valid counters stays in the table with the reason."""
    batches, vms, seen = [], [], set()
    for directory in directories:
        events = read(directory)
        for batch in (e for e in events if e["event"] == "batch_result"):
            if (key := (batch["round"], batch["path"], batch["c"])) in seen:
                raise SystemExit(f"{directory}: round {key[0]}, {key[1]}, {key[2]} VMs is in two runs")
            seen.add(key)
            head = {"run": directory.name, "round": batch["round"], "path": batch["path"], "vms": batch["c"]}
            mine = [e for e in events if e["event"] == "consumer_valid" and e["key"].rpartition("-")[0] == batch["id"]]
            for e in mine:
                io, row = e.get("io"), {**head, "vm": e["key"], "total_s": round(e["total_s"], 1)}
                row["io_error"] = e.get("io_error") or ""
                for role in ROLES:
                    for part in ("until_compute", "compute"):
                        for name in COUNTERS:
                            value = (io or {}).get(role, {}).get(part, {}).get(name, "")
                            row[f"{role}_{part}_{name}"] = value
                vms.append(row)
            good = [e["io"] for e in mine if e.get("io")]
            row = {**head, "vms_ok": batch["ok"], "vms_with_io": len(good)}
            row["wall_s"] = "" if batch["wall_s"] is None else round(batch["wall_s"], 1)
            whole = len(good) == batch["c"]  # a sum over some of the VMs would look like less I/O
            for role in (None, *ROLES):
                for name in COUNTERS:
                    values = [total(io, name, role) for io in good if role is None or role in io]
                    label = f"{role or 'all'}_{name}"
                    row[f"sum_{label}"] = sum(values) if whole and values else ""
                    row[f"median_{label}"] = statistics.median(values) if values else ""
            batches.append(row)
    return batches, vms


def export(directories, output):
    batches, vms = collect(directories)
    if not batches:
        raise SystemExit("no finished batch")
    output.mkdir(parents=True)
    for name, rows in (("batches.csv", batches), ("vms.csv", vms)):
        if rows:
            with (output / name).open("w", newline="") as stream:
                writer = csv.DictWriter(stream, list(rows[0]))
                writer.writeheader()
                writer.writerows(rows)
    missing = sum(b["vms"] - b["vms_with_io"] for b in batches)
    return {"batches": len(batches), "vms": len(vms), "vms_without_counters": missing}
