"""Isolate SquashFS traversal and the pure structural comparison from the API process."""

import json
import os
import resource
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

from palimpsest_local import base_migration as structure
from palimpsest_local import layer_composition as composition
from pydantic import Field, TypeAdapter, ValidationError
from typing_extensions import TypedDict

from palimpsest_hub.services.migration_squashfs import READER_VERSION as SQUASHFS_VERSION
from palimpsest_hub.services.migration_squashfs import InspectionError, inspect_layer, inspect_root

READER_VERSION = SQUASHFS_VERSION + ":worker-v1"
MAX_OUTPUT = 4 * 1024 * 1024
_CPU_SECONDS = 30
_MAX_MEMORY = 768 * 1024 * 1024
_MAX_OCCURRENCE_ENTRIES = 600_000

_Digest = Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")]
_LayerDigests = Annotated[list[_Digest], Field(min_length=1)]


class _CompositionAudience(TypedDict):
    visibility: composition.Visibility
    owner: str | None
    project: str | None


class _CompositionBase(TypedDict):
    digest: _Digest
    arch: str | None
    os_family: str | None
    os_release: str | None
    audience: _CompositionAudience


class _CompositionLayer(TypedDict):
    digest: _Digest
    arch: str | None
    audience: _CompositionAudience
    parent: _Digest | None
    base: _CompositionBase | None
    complete_chain: bool
    # Only the worker may supply listing evidence.
    listing: Annotated[list[object], Field(max_length=0)]
    lister_available: Literal[False]


class _CompositionSpec(TypedDict):
    base: _CompositionBase
    ordered: _LayerDigests
    records: dict[_Digest, _CompositionLayer]
    audiences: list[_CompositionAudience]
    base_layers: _LayerDigests


_COMPOSITION_SPEC = TypeAdapter(_CompositionSpec)


class InspectionRefused(ValueError):
    """Required root or structural evidence is invalid or unavailable."""


class InspectionCapacity(RuntimeError):
    """No bounded authoritative result could be emitted."""


def _limit():
    resource.setrlimit(resource.RLIMIT_CPU, (_CPU_SECONDS, _CPU_SECONDS))
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_OUTPUT, MAX_OUTPUT))
    if sys.platform.startswith("linux"):
        resource.setrlimit(resource.RLIMIT_AS, (_MAX_MEMORY, _MAX_MEMORY))


def _composition_report(spec, listings):
    def base_identity(item):
        if item is None:
            return None
        return composition.BaseIdentity(
            **{**item, "audience": composition.Audience(**item["audience"])},
        )

    base = base_identity(spec["base"])
    records = {
        digest: composition.LayerRecord(
            **{**record, "audience": composition.Audience(**record["audience"]), "base": base_identity(record["base"])}
        )
        for digest, record in spec["records"].items()
    }
    for digest, entries in listings.items():
        records[digest] = replace(records[digest], listing=entries, lister_available=True)
    report = composition.check(
        base,
        spec["ordered"],
        records,
        set(records) | {base.digest},
        source_audiences=[composition.Audience(**item) for item in spec["audiences"]],
    )
    digest = report.digest
    return {
        "report": json.loads(report.canonical_json()),
        "report_digest": digest,
        "acknowledgement_digest": (
            composition.acknowledgement_digest(report.ordered_digests, digest)
            if report.verdict == "acknowledgement-required"
            else None
        ),
    }


def _composition_worker(scratch, mode, spec):
    try:
        spec = _COMPOSITION_SPEC.validate_python(spec, strict=True, extra="forbid")
    except ValidationError:
        raise InspectionRefused("Invalid composition inspection spec") from None
    if mode == "composition-root":
        roots = {
            digest: inspect_root(scratch / digest[7:])
            for digest in dict.fromkeys((*spec["base_layers"], *spec["ordered"]))
        }
        top = roots[spec["base_layers"][-1]]
        if any(roots[digest] != top for digest in spec["ordered"]):
            raise InspectionRefused("Composition layer root metadata differs from the effective base root")
        return {"root_admitted": True}
    listings = {}
    entries = 0
    for digest in dict.fromkeys(spec["ordered"]):
        if digest not in spec["records"]:
            continue
        result = inspect_layer(scratch / digest[7:])
        entries += len(result.entries)
        if entries > _MAX_OCCURRENCE_ENTRIES:
            break
        if result.complete:
            listings[digest] = result.entries
    return _composition_report(spec, listings)


def _worker(scratch, mode, specs):
    if mode in ("composition-root", "composition-entries"):
        return _composition_worker(scratch, mode, specs)
    if mode not in ("root", "entries"):
        raise InspectionRefused("Unknown inspection mode")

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


def inspect_composition(scratch, spec, deadline):
    if _run(scratch, spec, "composition-root", min(deadline, monotonic() + 15)) != {"root_admitted": True}:
        raise InspectionRefused("Required composition root evidence is unavailable")
    result = _run(scratch, spec, "composition-entries", deadline)
    if result is not None:
        return result
    # No entries output (timeout, crash or malformed output) supplies no listing
    # evidence: every listed layer is unverified and the report is refused. The
    # spec is Hub-built and was already validated by the root worker.
    try:
        spec = _COMPOSITION_SPEC.validate_python(json.loads(json.dumps(spec)), strict=True, extra="forbid")
    except ValidationError:
        raise InspectionRefused("Invalid composition inspection spec") from None
    return _composition_report(spec, {})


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
        try:
            scratch, mode = sys.argv[1:]
            specs = json.load(sys.stdin)
        except (ValueError, RecursionError):
            raise InspectionRefused("Invalid inspection worker request") from None
        value = _worker(Path(scratch), mode, specs)
        result = json.dumps(value, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")
    except (InspectionRefused, InspectionError, structure.MigrationInputError):
        sys.exit(2)
    except MemoryError:
        sys.exit(1)
    if len(result) > MAX_OUTPUT:
        sys.exit(3)
    sys.stdout.buffer.write(result)
