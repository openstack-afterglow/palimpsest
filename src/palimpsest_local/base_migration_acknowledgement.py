"""Pure admission policy for managed base migrations, not an authority or replay store."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal
from uuid import UUID

from .image_manifest import NATIVE_EXECUTION_PLATFORM

MigrationVerdict = Literal["clean", "conflict", "incomplete"]
MigrationAction = Literal["create-combination", "start", "resume"]
RestartPolicy = Literal["no", "unless-stopped"]

_VERDICTS = ("clean", "conflict", "incomplete")
_RELEASES = ("22.04", "24.04", "26.04")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


class Outcome(StrEnum):
    ALLOW = "allow"
    REQUIRE_ACKNOWLEDGEMENT = "require-acknowledgement"
    REFUSE = "refuse"


class Reason(StrEnum):
    CLEAN = "clean"
    RISK_ACKNOWLEDGED = "risk-acknowledged"
    ACKNOWLEDGEMENT_REQUIRED = "acknowledgement-required"
    ACKNOWLEDGEMENT_MISMATCH = "acknowledgement-mismatch"
    UNSUPPORTED_ACTION = "unsupported-action"
    AUTHENTICATION_FAILED = "authentication-failed"
    AUTHORIZATION_FAILED = "authorization-failed"
    OWNERSHIP_FAILED = "ownership-failed"
    VISIBILITY_FAILED = "visibility-failed"
    INTEGRITY_FAILED = "integrity-failed"
    QUOTA_FAILED = "quota-failed"
    INVALID_OCI_ROOT_PREFIX = "invalid-oci-root-prefix"
    RECORDED_BASE_MISMATCH = "recorded-base-mismatch"
    UNVERIFIED_REPORT = "unverified-report"
    INVALID_REPORT = "invalid-report"
    ROOT_ADMISSION_FAILED = "root-admission-failed"
    UNSUPPORTED_OS_FAMILY = "unsupported-os-family"
    UNSUPPORTED_OS_RELEASE = "unsupported-os-release"
    UNSUPPORTED_RELEASE_STEP = "unsupported-release-step"
    UNSUPPORTED_ARCHITECTURE = "unsupported-architecture"
    UNSUPPORTED_RUNTIME = "unsupported-runtime"
    INVALID_LAUNCH_TARGET = "invalid-launch-target"
    SAME_BASE_MANIFEST = "same-base-manifest"
    SAME_BASE_PAYLOADS = "same-base-payloads"
    INVALID_EXTENSION_STATUS = "invalid-extension-status"
    NON_CLEAN_EXTENSION = "non-clean-extension"
    INVALID_RESTART_POLICY = "invalid-restart-policy"
    AUTOMATIC_RESTART_FORBIDDEN = "automatic-restart-forbidden"


@dataclass(frozen=True, slots=True)
class MigrationImage:
    os_family: str
    os_version: str
    platform: str


@dataclass(frozen=True, slots=True)
class MigrationBase(MigrationImage):
    manifest_digest: str
    payload_digests: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class MigrationPair:
    existing_image: MigrationImage
    old_base: MigrationBase
    new_base: MigrationBase


@dataclass(frozen=True, slots=True, kw_only=True)
class MigrationReport:
    """Admission facts from a sealed report; an ordinary ancestor contributes None."""

    verdict: MigrationVerdict
    digest: str
    inputs_complete: bool
    root_admitted: bool
    existing_risk: MigrationVerdict | None
    new_base_risk: MigrationVerdict | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AdmissionChecks:
    """Trusted caller checks, not request fields. Unknown results must not pass."""

    authenticated: bool
    authorized: bool
    ownership_valid: bool
    visibility_valid: bool
    integrity_valid: bool
    quota_available: bool
    oci_root_prefix_valid: bool
    recorded_base_matches: bool
    report_verified: bool


@dataclass(frozen=True, slots=True)
class LaunchTarget:
    publication_id: UUID
    manifest_digest: str
    instance_id: UUID | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class CompatibilityAcknowledgement:
    acknowledge_compatibility_risk: bool
    report_digest: str
    old_base_manifest_digest: str
    new_base_manifest_digest: str
    action: MigrationAction
    operation_id: str
    launch_target: LaunchTarget | None = None


@dataclass(frozen=True, slots=True)
class MigrationDecision:
    outcome: Outcome
    reason: Reason
    effective_risk: MigrationVerdict | None = None
    restart_policy: RestartPolicy | None = None


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and _DIGEST.fullmatch(value) is not None


def _hard_failure(
    report: MigrationReport | None,
    pair: MigrationPair,
    checks: AdmissionChecks,
    action: MigrationAction,
    runtime_lane: str | None,
    launch_target: LaunchTarget | None,
) -> Reason | None:
    if action not in ("create-combination", "start", "resume"):
        return Reason.UNSUPPORTED_ACTION
    for passed, reason in (
        (checks.authenticated, Reason.AUTHENTICATION_FAILED),
        (checks.authorized, Reason.AUTHORIZATION_FAILED),
        (checks.ownership_valid, Reason.OWNERSHIP_FAILED),
        (checks.visibility_valid, Reason.VISIBILITY_FAILED),
        (checks.integrity_valid, Reason.INTEGRITY_FAILED),
        (checks.quota_available, Reason.QUOTA_FAILED),
        (checks.oci_root_prefix_valid, Reason.INVALID_OCI_ROOT_PREFIX),
        (checks.recorded_base_matches, Reason.RECORDED_BASE_MISMATCH),
    ):
        if passed is not True:
            return reason

    if report is None or checks.report_verified is not True:
        return Reason.UNVERIFIED_REPORT
    if report.root_admitted is not True:
        return Reason.ROOT_ADMISSION_FAILED
    if (
        not _is_digest(report.digest)
        or report.verdict not in _VERDICTS
        or type(report.inputs_complete) is not bool
        or (not report.inputs_complete and report.verdict != "incomplete")
        or (report.existing_risk is not None and report.existing_risk not in _VERDICTS)
        or (report.new_base_risk is not None and report.new_base_risk not in _VERDICTS)
    ):
        return Reason.INVALID_REPORT

    old, new = pair.old_base, pair.new_base
    images = (pair.existing_image, old, new)
    if any(image.platform != NATIVE_EXECUTION_PLATFORM for image in images):
        return Reason.UNSUPPORTED_ARCHITECTURE
    if action in ("start", "resume"):
        if runtime_lane != "amd64-openstack":
            return Reason.UNSUPPORTED_RUNTIME
        if (
            not isinstance(launch_target, LaunchTarget)
            or not isinstance(launch_target.publication_id, UUID)
            or not _is_digest(launch_target.manifest_digest)
            or (action == "resume" and launch_target.instance_id is None)
            or (launch_target.instance_id is not None and not isinstance(launch_target.instance_id, UUID))
        ):
            return Reason.INVALID_LAUNCH_TARGET
    if any(image.os_family != "ubuntu" for image in images):
        return Reason.UNSUPPORTED_OS_FAMILY
    if any(image.os_version not in _RELEASES for image in images):
        return Reason.UNSUPPORTED_OS_RELEASE
    new_release = _RELEASES.index(new.os_version)
    if any(new_release - _RELEASES.index(image.os_version) not in (0, 1) for image in (pair.existing_image, old)):
        return Reason.UNSUPPORTED_RELEASE_STEP
    for base in (old, new):
        if (
            not _is_digest(base.manifest_digest)
            or not isinstance(base.payload_digests, tuple)
            or not base.payload_digests
            or not all(_is_digest(digest) for digest in base.payload_digests)
        ):
            return Reason.INTEGRITY_FAILED
    if old.manifest_digest == new.manifest_digest:
        return Reason.SAME_BASE_MANIFEST
    if old.payload_digests == new.payload_digests:
        return Reason.SAME_BASE_PAYLOADS
    return None


def decide_migration(
    *,
    report: MigrationReport | None,
    pair: MigrationPair,
    checks: AdmissionChecks,
    action: MigrationAction,
    operation_id: str,
    is_extension: bool,
    acknowledgement: CompatibilityAcknowledgement | None = None,
    runtime_lane: str | None = None,
    launch_target: LaunchTarget | None = None,
    restart_policy: RestartPolicy | None = None,
    automatic_restart_enabled: bool = False,
) -> MigrationDecision:
    """Decide risk admission before side effects using already verified authority and inputs.

    `report_verified` attests the authoritative report covers the existing image, both
    bases, validated lineage facts and, for start/resume, the selected publication.
    `authorized` includes separate operator approval for managed launches.
    Resume requires the retained instance UUID in the launch target.
    The caller must supply a trusted operation ID unique per fresh attempt and scoped to
    the authenticated caller. Only the current request's dedicated control can produce an
    acknowledgement; a prior operation's persisted approval is not a source of intent.
    Identical inputs get the same decision; transport replay and side-effect deduplication
    belong to the caller. This function does not confirm runtime compatibility.
    """
    failure = _hard_failure(report, pair, checks, action, runtime_lane, launch_target)
    if failure is not None:
        return MigrationDecision(Outcome.REFUSE, failure)
    assert report is not None  # An absent report cannot pass hard admission.

    risks = (report.verdict, report.existing_risk, report.new_base_risk)
    effective: MigrationVerdict = (
        "incomplete" if "incomplete" in risks else "conflict" if "conflict" in risks else "clean"
    )
    if type(is_extension) is not bool:
        return MigrationDecision(Outcome.REFUSE, Reason.INVALID_EXTENSION_STATUS, effective)
    if is_extension and effective != "clean":
        return MigrationDecision(Outcome.REFUSE, Reason.NON_CLEAN_EXTENSION, effective)
    if restart_policy not in (None, "no", "unless-stopped") or type(automatic_restart_enabled) is not bool:
        return MigrationDecision(Outcome.REFUSE, Reason.INVALID_RESTART_POLICY, effective)
    if effective == "clean":
        return MigrationDecision(Outcome.ALLOW, Reason.CLEAN, effective, restart_policy)
    if restart_policy == "unless-stopped" or automatic_restart_enabled:
        return MigrationDecision(Outcome.REFUSE, Reason.AUTOMATIC_RESTART_FORBIDDEN, effective)
    if (
        not isinstance(acknowledgement, CompatibilityAcknowledgement)
        or acknowledgement.acknowledge_compatibility_risk is not True
    ):
        return MigrationDecision(Outcome.REQUIRE_ACKNOWLEDGEMENT, Reason.ACKNOWLEDGEMENT_REQUIRED, effective)
    if (
        acknowledgement.report_digest != report.digest
        or acknowledgement.old_base_manifest_digest != pair.old_base.manifest_digest
        or acknowledgement.new_base_manifest_digest != pair.new_base.manifest_digest
        or acknowledgement.action != action
        or (action in ("start", "resume") and acknowledgement.launch_target != launch_target)
        or not operation_id
        or acknowledgement.operation_id != operation_id
    ):
        return MigrationDecision(Outcome.REQUIRE_ACKNOWLEDGEMENT, Reason.ACKNOWLEDGEMENT_MISMATCH, effective)
    return MigrationDecision(Outcome.ALLOW, Reason.RISK_ACKNOWLEDGED, effective, "no")
