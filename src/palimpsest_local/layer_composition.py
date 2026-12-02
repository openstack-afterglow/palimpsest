"""Check an ordered layer composition against supplied declarations and listings only."""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterator, Mapping, Sequence, Set
from dataclasses import asdict, dataclass
from typing import Literal

from . import base_migration
from .base_migration import Entry
from .identity_paths import classify_identity_path, covers_identity_path

SCHEMA = "palimpsest.layer-composition-check.v1"
MAX_FINDINGS = 2000
PACKAGE_STATE_POLICY = (
    "The topmost layer touching a package database path wins by overwrite or deletion. "
    "Touches by multiple layers under one package-state prefix require acknowledgement. "
    "Lower package metadata is not merged or reconciled; installed-package consistency is unverified."
)
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_SUPPORTED_UBUNTU_RELEASES = frozenset({"22.04", "24.04", "26.04"})

Visibility = Literal["private", "internal", "public"]
Verdict = Literal["clean", "acknowledgement-required", "refused"]
Severity = Literal["refusal", "acknowledgement"]
StageStatus = Literal["passed", "failed", "unverified"]


@dataclass(frozen=True, slots=True)
class BaseIdentity:
    digest: str | None
    arch: str | None
    os_family: str | None
    os_release: str | None
    audience: Audience | None


@dataclass(frozen=True, slots=True)
class Audience:
    """A private owner, an internal project, or the public.

    A private record's project, when supplied, is evidence that its owner belongs to
    that project. Read permission alone does not establish that relationship.
    """

    visibility: Visibility
    owner: str | None = None
    project: str | None = None


@dataclass(frozen=True, slots=True)
class LayerRecord:
    digest: str
    arch: str | None
    audience: Audience
    parent: str | None = None
    base: BaseIdentity | None = None
    complete_chain: bool = False
    listing: tuple[Entry, ...] = ()
    lister_available: bool = False


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    code: str
    layer_index: int | None = None
    layer: str | None = None
    related_layer: str | None = None
    path: str | None = None
    entry_kind: str | None = None
    earlier_path: str | None = None
    earlier_kind: str | None = None
    package_state_prefix: str | None = None


@dataclass(frozen=True, slots=True)
class Stages:
    structure: StageStatus
    filesystem: StageStatus
    distribution_abi: Literal["unverified"] = "unverified"
    kernel_device: Literal["unverified"] = "unverified"
    smoke_test: Literal["unverified"] = "unverified"


@dataclass(frozen=True, slots=True)
class CompositionReport:
    base: BaseIdentity
    ordered_digests: tuple[str, ...]
    verdict: Verdict
    audience: Audience | None
    stages: Stages
    findings: tuple[Finding, ...]
    refusal_count: int
    acknowledgement_count: int
    package_state_conflict_count: int
    findings_truncated: bool
    all_findings_digest: str
    package_state_policy: str = PACKAGE_STATE_POLICY
    schema: str = SCHEMA

    def canonical_json(self) -> bytes:
        """Encode the report without a self-referential digest field."""
        return _canonical_json(asdict(self))

    @property
    def digest(self) -> str:
        return _sha256(self.canonical_json())


def _canonical_json(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("utf-8")


def _sha256(value: bytes) -> str:
    return "sha256:" + hashlib.sha256(value).hexdigest()


def acknowledgement_digest(ordered_digests: Sequence[str], report_digest: str) -> str:
    """Bind a risk acknowledgement to the exact ordered digests and report identity."""
    return _sha256(_canonical_json({"ordered_digests": list(ordered_digests), "report_digest": report_digest}))


def verify_acknowledgement(report: CompositionReport, supplied_digest: str | None) -> bool:
    """Verify an acknowledgement binding, not authority, actor, or freshness."""
    return (
        report.verdict == "acknowledgement-required"
        and isinstance(supplied_digest, str)
        and _DIGEST.fullmatch(supplied_digest) is not None
        and hmac.compare_digest(supplied_digest, acknowledgement_digest(report.ordered_digests, report.digest))
    )


class _Findings:
    def __init__(self) -> None:
        self.refusals: list[Finding] = []
        self.acknowledgements: list[Finding] = []
        self.counts: Counter[Severity] = Counter()
        self.digest = hashlib.sha256()

    def add(
        self,
        severity: Severity,
        code: str,
        index: int | None = None,
        layer: str | None = None,
        related: str | None = None,
        *,
        path: str | None = None,
        kind: str | None = None,
        earlier_path: str | None = None,
        earlier_kind: str | None = None,
        package_state_prefix: str | None = None,
    ) -> None:
        self.counts[severity] += 1
        finding = Finding(
            severity, code, index, layer, related, path, kind, earlier_path, earlier_kind, package_state_prefix
        )
        # Hash even the findings omitted from the bounded display. JSON escapes record newlines.
        self.digest.update(_canonical_json(asdict(finding)))
        self.digest.update(b"\n")
        if severity == "refusal" and len(self.refusals) < MAX_FINDINGS:
            if len(self.refusals) + len(self.acknowledgements) == MAX_FINDINGS:
                self.acknowledgements.pop()
            self.refusals.append(finding)
        elif severity == "acknowledgement" and len(self.refusals) + len(self.acknowledgements) < MAX_FINDINGS:
            self.acknowledgements.append(finding)


class _AudienceIntersection:
    def __init__(self) -> None:
        self.owners: set[str] = set()
        self.internal_projects: set[str] = set()
        self.private_projects: set[str] = set()
        self.complete = True

    def include(self, audience: Audience) -> bool:
        if audience.visibility == "private" and audience.owner:
            self.owners.add(audience.owner)
            if audience.project:
                self.private_projects.add(audience.project)
        elif audience.visibility == "internal" and audience.project:
            self.internal_projects.add(audience.project)
        elif audience.visibility != "public":
            self.complete = False
            return False
        return True

    def resolve(self) -> Audience | None:
        if len(self.owners) > 1 or len(self.internal_projects) > 1:
            return None
        project = next(iter(self.internal_projects), None)
        if self.owners:
            if project is not None and project not in self.private_projects:
                return None
            return Audience("private", owner=next(iter(self.owners)), project=project)
        return Audience("internal", project=project) if project is not None else Audience("public")


def _valid_digest(value: str | None) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _base_issues(declared: BaseIdentity, chosen: BaseIdentity) -> Iterator[str]:
    if not _valid_digest(declared.digest):
        yield "base-undeclared" if not declared.digest else "base-digest-invalid"
    elif _valid_digest(chosen.digest) and declared.digest != chosen.digest:
        yield "base-mismatch"
    if not declared.arch:
        yield "architecture-undeclared"
    elif chosen.arch and declared.arch != chosen.arch:
        yield "architecture-mismatch"
    if not declared.os_family:
        yield "os-family-undeclared"
    elif chosen.os_family and declared.os_family != chosen.os_family:
        yield "os-family-mismatch"
    if not declared.os_release:
        yield "os-release-undeclared"
    elif chosen.os_release and declared.os_release != chosen.os_release:
        yield "os-release-mismatch"
    if (
        declared.os_family
        and declared.os_release
        and (declared.os_family != "ubuntu" or declared.os_release not in _SUPPORTED_UBUNTU_RELEASES)
    ):
        yield "unsupported-os"


def _check_chain(
    layer: LayerRecord,
    index: int,
    base: BaseIdentity,
    positions: Mapping[str, int],
    store: Mapping[str, LayerRecord],
    readable_digests: Set[str],
    audience: _AudienceIntersection,
    findings: _Findings,
) -> None:
    visited: set[str] = set()
    current = layer
    resolved_base = False
    while True:
        visited.add(current.digest)
        related = current.digest if current is not layer else None
        codes: set[str] = set()
        if current.complete_chain is not True:
            codes.add("incomplete-chain")
            audience.complete = False
        if not current.arch:
            codes.add("architecture-undeclared")
        elif base.arch and current.arch != base.arch:
            codes.add("architecture-mismatch")
        if current.base is not None:
            resolved_base = True
            codes.update(_base_issues(current.base, base))
        if not audience.include(current.audience):
            codes.add("visibility-undeclared")
        if current is not layer and positions.get(current.digest, -1) > index:
            codes.add("order-inversion")
        for code in sorted(codes):
            findings.add("refusal", code, index, layer.digest, related)
        parent = current.parent
        if parent is None:
            if not resolved_base:
                findings.add("refusal", "base-undeclared", index, layer.digest)
            return
        if parent in visited:
            audience.complete = False
            findings.add("refusal", "cyclic-chain", index, layer.digest, parent)
            return
        if not _valid_digest(parent) or (following := store.get(parent)) is None or following.digest != parent:
            audience.complete = False
            findings.add("refusal", "incomplete-chain", index, layer.digest, parent)
            return
        if parent not in readable_digests:
            audience.complete = False
            findings.add("refusal", "unreadable-layer", index, layer.digest, parent)
            return
        current = following


def _parents(path: str) -> Iterator[str]:
    position = path.find("/")
    while position != -1:
        yield path[:position]
        position = path.find("/", position + 1)


def _package_prefixes(path: str, *, hide: bool) -> Iterator[str]:
    for prefix in base_migration.PACKAGE_STATE_PREFIXES:
        if path == prefix or path.startswith(prefix + "/") or (hide and prefix.startswith(path + "/")):
            yield prefix


def _entry_kind(entry: Entry) -> str | None:
    return "whiteout" if entry.whiteout else "opaque" if entry.opaque else entry.kind


@dataclass(frozen=True, slots=True)
class _ListedLayer:
    index: int
    digest: str
    entries: Mapping[str, Entry]


def _check_filesystem(layers: Sequence[_ListedLayer], findings: _Findings) -> tuple[bool, int]:
    """Compare each listing to prior listed content only, never to base or omitted ancestors."""
    held: dict[str, tuple[str, str | None, Entry]] = {}
    ordinary_touches: dict[str, tuple[str, str | None, Entry]] = {}
    package_touches: dict[str, tuple[str, str, str | None]] = {}
    overlapping_packages: set[str] = set()
    filesystem_failed = False
    for layer in layers:
        # Compare against lower layers, not entries earlier in this same listing.
        descendants: dict[bool, list[str]] = {}
        hide_roots: set[str] = set()
        added: dict[str, tuple[str, str | None, Entry]] = {}
        for path in sorted(layer.entries):
            entry = layer.entries[path]
            kind = _entry_kind(entry)
            hide = entry.whiteout or entry.opaque
            replaces_subtree = hide or entry.kind != "dir"
            if replaces_subtree:
                hide_roots.add(path)
            # Capture-only roots such as var/lib/cloud and .palimpsest are not identity
            # trees. Only the fixed rules can exempt this target, independent of listings.
            exempt = hide and covers_identity_path(path)
            if not entry.whiteout and not exempt:
                added[path] = (layer.digest, kind, entry)
            if not hide and classify_identity_path(path) == "refused":
                findings.add("refusal", "identity-restoration", layer.index, layer.digest, path=path, kind=kind)
                filesystem_failed = True
                continue
            below_opaque = False
            for ancestor in _parents(path):
                own = layer.entries.get(ancestor)
                if own is not None:
                    if own.opaque:
                        below_opaque = True
                        break  # This layer hides all lower entries below the opaque directory.
                    continue
                blocker = held.get(ancestor)
                if blocker is None or blocker[1] in {"dir", "opaque"}:
                    continue
                # Fail closed rather than traverse a lower non-directory. An explicit
                # same-layer directory replacement is admitted by base_migration.flatten.
                findings.add(
                    "refusal",
                    "ancestor-not-directory",
                    layer.index,
                    layer.digest,
                    blocker[0],
                    path=path,
                    kind=kind,
                    earlier_path=ancestor,
                    earlier_kind=blocker[1],
                )
                filesystem_failed = True
                break

            if not exempt:
                earlier_path = path
                earlier = held.get(path) if hide else ordinary_touches.get(path)
                # Ordinary directories merge children. Only a visible, non-opaque lower
                # directory with the same attributes can merge without overwriting metadata.
                if (
                    not replaces_subtree
                    and not below_opaque
                    and earlier is not None
                    and earlier[1] == "dir"
                    and held.get(path) is earlier
                    and entry.xattrs is not None
                    and earlier[2].xattrs is not None
                    and base_migration._same(earlier[2], entry) is True
                ):
                    earlier = None
                if replaces_subtree and (earlier is None or (hide and earlier[1] == "opaque")):
                    if hide not in descendants:
                        descendants[hide] = sorted(
                            item for item, (_, role, _) in held.items() if not hide or role != "opaque"
                        )
                    candidates = descendants[hide]
                    prefix = path + "/"
                    offset = bisect_left(candidates, prefix)
                    if offset < len(candidates) and candidates[offset].startswith(prefix):
                        earlier_path = candidates[offset]
                        earlier = held[earlier_path]
                    else:
                        earlier = None
                if earlier is not None:
                    findings.add(
                        "acknowledgement",
                        "path-conflict",
                        layer.index,
                        layer.digest,
                        earlier[0],
                        path=path,
                        kind=kind,
                        earlier_path=earlier_path,
                        earlier_kind=earlier[1],
                    )

            for prefix in _package_prefixes(path, hide=replaces_subtree):
                earlier = package_touches.setdefault(prefix, (layer.digest, path, kind))
                if earlier[0] == layer.digest or prefix in overlapping_packages:
                    continue
                overlapping_packages.add(prefix)
                findings.add(
                    "acknowledgement",
                    "package_state_conflict",
                    layer.index,
                    layer.digest,
                    earlier[0],
                    path=path,
                    kind=kind,
                    earlier_path=earlier[1],
                    earlier_kind=earlier[2],
                    package_state_prefix=prefix,
                )

        if hide_roots:
            held = {
                path: source
                for path, source in held.items()
                if path not in hide_roots and hide_roots.isdisjoint(_parents(path))
            }
        held.update(added)
        ordinary_touches.update(added)
    return filesystem_failed, len(overlapping_packages)


def check(
    base: BaseIdentity,
    ordered_digests: Sequence[str],
    store: Mapping[str, LayerRecord],
    readable_digests: Set[str],
    *,
    source_audiences: Sequence[Audience] = (),
) -> CompositionReport:
    """Evaluate trusted store records and a caller's explicit read grants.

    The store mapping includes omitted ancestors; only ordered digests contribute filesystem
    entries. A layer may inherit its base declaration from a recorded ancestor, but the
    chosen base always requires a read grant and participates in the audience intersection.
    Report detail is ordered by refusal first, then discovery in requested layer and sorted path order.
    """
    ordered = tuple(ordered_digests)
    findings = _Findings()
    audience = _AudienceIntersection()
    if not _valid_digest(base.digest):
        findings.add("refusal", "base-digest-invalid" if base.digest else "base-undeclared")
        audience.complete = False
        report_base = BaseIdentity(None, None, None, None, None)
    elif base.digest not in readable_digests:
        findings.add("refusal", "unreadable-base")
        audience.complete = False
        report_base = BaseIdentity(base.digest, None, None, None, None)
    else:
        report_base = base
        for code in _base_issues(base, base):
            findings.add("refusal", code)
        if base.audience is None or not audience.include(base.audience):
            findings.add("refusal", "base-visibility-undeclared")
            audience.complete = False
    for source in source_audiences:
        if not audience.include(source):
            findings.add("refusal", "visibility-undeclared")
    positions: dict[str, int] = {}
    for index, digest in enumerate(ordered):
        positions.setdefault(digest, index)

    listed: list[_ListedLayer] = []
    filesystem_unverified = False
    filesystem_refusals = 0
    for index, digest in enumerate(ordered):
        if positions[digest] != index:
            findings.add("refusal", "duplicate-digest", index, digest)
            continue
        if not _valid_digest(digest):
            findings.add("refusal", "layer-digest-invalid", index, digest)
            audience.complete = False
            filesystem_unverified = True
            continue
        layer = store.get(digest)
        if layer is None or layer.digest != digest:
            findings.add("refusal", "layer-not-in-store", index, digest)
            audience.complete = False
            filesystem_unverified = True
            continue
        if digest not in readable_digests:
            findings.add("refusal", "unreadable-layer", index, digest)
            audience.complete = False
            filesystem_unverified = True
            continue
        _check_chain(layer, index, report_base, positions, store, readable_digests, audience, findings)
        if layer.parent is not None and positions.get(layer.parent, len(ordered)) >= index:
            findings.add("acknowledgement", "parent-omitted", index, digest, layer.parent)
        if layer.lister_available is True:
            try:
                entries = base_migration._listing(layer.listing)
            except (base_migration.MigrationInputError, TypeError):
                # Bad listing input is incomplete evidence, not an acknowledgeable overlap.
                pass
            else:
                listed.append(_ListedLayer(index, digest, entries))
                continue
        filesystem_unverified = True
        filesystem_refusals += 1
        findings.add("refusal", "filesystem-unverified", index, digest)

    effective_audience = audience.resolve()
    if effective_audience is None:
        findings.add("refusal", "empty-audience-intersection")
    if not audience.complete:
        effective_audience = None

    structure_refusals = findings.counts["refusal"] - filesystem_refusals
    filesystem_failed, package_state_conflict_count = _check_filesystem(listed, findings)
    refusals, acknowledgements = findings.counts["refusal"], findings.counts["acknowledgement"]
    retained = (*findings.refusals, *findings.acknowledgements)
    return CompositionReport(
        base=report_base,
        ordered_digests=ordered,
        verdict="refused" if refusals else "acknowledgement-required" if acknowledgements else "clean",
        audience=effective_audience,
        stages=Stages(
            structure="failed" if structure_refusals else "passed",
            filesystem="unverified" if filesystem_unverified else "failed" if filesystem_failed else "passed",
        ),
        findings=retained,
        refusal_count=refusals,
        acknowledgement_count=acknowledgements,
        package_state_conflict_count=package_state_conflict_count,
        findings_truncated=refusals + acknowledgements > len(retained),
        all_findings_digest="sha256:" + findings.digest.hexdigest(),
    )
