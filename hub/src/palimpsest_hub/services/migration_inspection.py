"""Isolate SquashFS traversal and the pure structural comparison from the API process."""

import json
import os
import resource
import subprocess
import sys
from pathlib import Path
from time import monotonic

from palimpsest_local import base_migration as structure

from palimpsest_hub.services.migration_squashfs import READER_VERSION as SQUASHFS_VERSION
from palimpsest_hub.services.migration_squashfs import InspectionError, inspect_layer, inspect_root

READER_VERSION = SQUASHFS_VERSION + ":worker-v1"
MAX_OUTPUT = 4 * 1024 * 1024
_CPU_SECONDS = 30
_MAX_MEMORY = 768 * 1024 * 1024
_MAX_OCCURRENCE_ENTRIES = 600_000


class InspectionRefused(ValueError):
    """Required root or structural evidence is invalid or unavailable."""


class InspectionCapacity(RuntimeError):
    """No bounded authoritative result could be emitted."""


def _limit():
    resource.setrlimit(resource.RLIMIT_CPU, (_CPU_SECONDS, _CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (_MAX_MEMORY, _MAX_MEMORY))


def _worker(scratch, mode, specs):
    def payload(item):
        return scratch / item["digest"][7:]

    if mode == "root":
        roots = {}
        for items in specs.values():
            for item in items:
                if item["digest"] not in roots:
                    roots[item["digest"]] = inspect_root(payload(item))
        top = roots[specs["new_base"][-1]["digest"]]
        if any(roots[item["digest"]] != top for item in specs["kept"]):
            raise InspectionRefused("Kept layer root metadata differs from the new effective root")
        return {"root_admitted": True}

    by_digest = {}
    complete, base_topology = True, True
    coverage, kept, base_lists = [], [], {}
    occurrence_entries = 0
    for role, items in specs.items():
        listings = []
        for index, item in enumerate(items):
            digest = item["digest"]
            result = None
            if occurrence_entries < _MAX_OCCURRENCE_ENTRIES:
                if digest not in by_digest:
                    by_digest[digest] = inspect_layer(payload(item))
                    # Check even an observation that the aggregate budget later excludes.
                    structure._listing(by_digest[digest].entries)
                result = by_digest[digest]
                occurrence_entries += len(result.entries)
                if occurrence_entries > _MAX_OCCURRENCE_ENTRIES:
                    result = None
            entries = result.entries if result is not None else ()
            topology = result is not None and result.topology_complete is True
            identity = (
                result is not None
                and result.identity_complete is True
                and all(
                    entry.whiteout or (entry.xattrs is not None and (entry.kind != "file" or entry.content is not None))
                    for entry in entries
                )
            )
            if not (topology and identity):
                complete = False
                reason = (
                    ("kept-topology-unavailable" if role == "kept" else "base-topology-unavailable")
                    if not topology
                    else "identity-unavailable"
                )
                item_coverage = {"role": role, "index": index, "layer": item["id"], "reason": reason}
                if result is not None and result.reason:
                    item_coverage["inspection_reason"] = result.reason
                coverage.append(item_coverage)
            if role == "kept":
                kept.append((item["id"], entries if topology else ()))
            else:
                listings.append(entries)
                base_topology &= topology
        if role != "kept":
            base_lists[role] = listings
    old, new = {}, {}
    if base_topology:
        old, new = (structure.flatten(base_lists[role]) for role in ("old_base", "new_base"))
    comparable = base_topology and all(entry.xattrs is not None for base in (old, new) for entry in base.values())
    if not comparable:
        old, new = {}, {}
        kept = [(identity, ()) for identity, _ in kept]
    report = structure.check(old, new, kept, complete=complete and comparable)
    return {"report": report, "coverage": coverage}


def _run(scratch, specs, mode, deadline):
    environment = {
        "PYTHONPATH": os.pathsep.join(str(Path(p or ".").resolve()) for p in sys.path if isinstance(p, str)),
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_ALL": "C",
    }
    with (scratch / (mode + ".json")).open("xb+") as output:
        remaining = deadline - monotonic()
        if remaining <= 0:
            return None
        try:
            done = subprocess.run(  # noqa: S603 — fixed executable, module and private worker path
                [sys.executable, "-m", __name__, str(scratch), mode],
                input=json.dumps(specs).encode("ascii"),
                stdout=output,
                stderr=subprocess.DEVNULL,
                cwd=scratch,
                env=environment,
                timeout=remaining,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        if done.returncode == 2:
            raise InspectionRefused("Invalid stored SquashFS structure or root metadata")
        if done.returncode == 3:
            raise InspectionCapacity("Migration report exceeds the byte bound")
        if done.returncode != 0:
            return None
        output.seek(0)
        try:
            return json.loads(output.read(MAX_OUTPUT + 1))
        except (ValueError, RecursionError):
            return None


def inspect_payloads(scratch, specs, deadline):
    if _run(scratch, specs, "root", min(deadline, monotonic() + 15)) != {"root_admitted": True}:
        raise InspectionRefused("Required SquashFS root evidence is unavailable")
    result = _run(scratch, specs, "entries", deadline)
    if result is not None:
        return result
    # Root has independently passed for the exact snapshots. Missing path
    # enumeration supplies no absence evidence anywhere in either base.
    return {
        "report": structure.check({}, {}, [(item["id"], ()) for item in specs["kept"]], complete=False),
        "coverage": [
            {
                "role": role,
                "index": index,
                "layer": item["id"],
                "reason": "kept-topology-unavailable" if role == "kept" else "base-topology-unavailable",
                "inspection_reason": "nonroot-worker-unavailable",
            }
            for role, items in specs.items()
            for index, item in enumerate(items)
        ],
    }


if __name__ == "__main__":
    _limit()
    try:
        value = _worker(Path(sys.argv[1]), sys.argv[2], json.load(sys.stdin))
        result = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    except (InspectionRefused, InspectionError, structure.MigrationInputError):
        sys.exit(2)
    except MemoryError:
        sys.exit(1)
    if len(result) > MAX_OUTPUT:
        sys.exit(3)
    sys.stdout.buffer.write(result)
