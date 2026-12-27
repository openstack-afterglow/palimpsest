"""Fail-closed typed routing for create and existing-run lifecycle operations."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from types import MappingProxyType
from typing import Any

from . import cloud_runtime, kvm, lima, log_stream, platforms, state
from .errors import ArtifactValidationError, RuntimeBusyError, StateError
from .oci_network import OCI_NETWORK_GUEST_ADDRESS
from .oci_run_request import LocalOCIRunRequest
from .refs import RunSpec, VolumeAttachment
from .runtime_types import (
    ALLOWED_RUNTIME_STATUSES,
    CapabilityErrorCategory,
    CloudImageInspectDetail,
    CommitResult,
    DispatchKey,
    ExecRequest,
    ExistingRunRecord,
    ExpectedRunIdentity,
    InspectBase,
    InspectLayer,
    InspectLifecycle,
    InspectPort,
    InspectRecord,
    InspectSshEndpoint,
    InspectVolume,
    LifecycleCursor,
    LifecycleResult,
    LifecycleWarningCategory,
    LogMode,
    LogStream,
    OCIRootInspectDetail,
    PreflightReport,
    PreflightReportPurpose,
    ProcessSession,
    ResolvedRunRequest,
    RunAggregationError,
    RunAggregationResult,
    RunAttachmentMode,
    RunRequestProvenance,
    RunRequestProvenanceStage,
    RunResult,
    RunSummary,
    RuntimeBackend,
    RuntimeCapabilityError,
    RuntimeKind,
    RuntimeOperation,
    RuntimePreflightError,
    RunVolumeIntent,
    _lifecycle_outcome_authentication_tag,
    _LifecycleAdapterOutcome,
    existing_record_subject_digest,
    run_request_subject_digest,
    snapshot_cloud_init,
)
from .state import StatePaths

_RECEIPT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_RUN_REQUEST_AUTHENTICATION_KEY = secrets.token_bytes(32)
_VOLUME_BINDING_AUTHENTICATION_KEY = secrets.token_bytes(32)
_PROJECT_VOLUME_BINDING_AUTHORITY = object()
_VOLUME_BINDING_RECEIPT_TTL_NS = 60 * 1_000_000_000
_MAX_ISSUED_VOLUME_BINDING_RECEIPTS = 4096
_ISSUED_VOLUME_BINDING_RECEIPTS: dict[str, tuple[str, int]] = {}
_VOLUME_BINDING_RECEIPT_LOCK = threading.Lock()


@dataclass(frozen=True, slots=True)
class _CreationReceipt:
    """Allowlisted adapter identity fields used only for post-create binding."""

    name: str
    run_id: str
    dispatch_key: DispatchKey
    status: str


@dataclass(frozen=True, slots=True, repr=False)
class _VolumeBindingReceipt:
    issuer_nonce: str
    expires_at_monotonic_ns: int
    authentication_tag: str


def _attachment_subject_digest(request: ResolvedRunRequest) -> str:
    payload = [
        {
            "name": volume.name,
            "mount_path": volume.mount_path,
            "host_path": str(volume.host_path) if volume.host_path is not None else None,
            "backend_name": volume.backend_name,
            "filesystem": volume.filesystem,
            "read_only": volume.read_only,
            "format": volume.format,
        }
        for volume in request.spec.volumes
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _final_attachment_subject_digest(final_spec: RunSpec) -> str:
    payload = [
        {
            "name": volume.name,
            "mount_path": volume.mount_path,
            "host_path": str(volume.host_path) if volume.host_path is not None else None,
            "backend_name": volume.backend_name,
            "filesystem": volume.filesystem,
            "read_only": volume.read_only,
            "format": volume.format,
        }
        for volume in final_spec.volumes
    ]
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _volume_binding_authentication_tag(
    request: ResolvedRunRequest,
    final_spec: RunSpec,
    dispatch_key: DispatchKey,
    issuer_nonce: str,
    expires_at_monotonic_ns: int,
) -> str:
    payload = {
        "nonce": issuer_nonce,
        "expires_at_monotonic_ns": expires_at_monotonic_ns,
        "logical_subject": run_request_subject_digest(request),
        "logical_provenance_nonce": request.provenance.issuer_nonce if request.provenance is not None else None,
        "attachment_subject": _final_attachment_subject_digest(final_spec),
        "dispatch_key": [dispatch_key.runtime_kind.value, dispatch_key.backend.value],
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(_VOLUME_BINDING_AUTHENTICATION_KEY, encoded, hashlib.sha256).hexdigest()


def _issue_volume_binding_receipt(
    request: ResolvedRunRequest,
    final_spec: RunSpec,
    *,
    dispatch_key: DispatchKey,
    _authority: object,
    now_ns: int | None = None,
) -> _VolumeBindingReceipt:
    """Project preparation's private handoff after it verifies managed sources."""

    if _authority is not _PROJECT_VOLUME_BINDING_AUTHORITY:
        raise StateError("volume binding receipt issuer is unauthorized")
    if not isinstance(request, ResolvedRunRequest) or not isinstance(final_spec, RunSpec):
        raise TypeError("volume binding receipt requires a resolved request and final RunSpec")
    if not isinstance(dispatch_key, DispatchKey) or dispatch_key != request.dispatch_key:
        raise StateError("volume binding receipt dispatch identity is invalid")
    _require_run_request_provenance(request)
    if request.attachments_bound:
        raise StateError("volume binding receipt requires a logical request")
    issued = time.monotonic_ns() if now_ns is None else now_ns
    if type(issued) is not int or issued < 0:
        raise StateError("volume binding receipt clock is invalid")
    expires = issued + _VOLUME_BINDING_RECEIPT_TTL_NS
    nonce = secrets.token_hex(32)
    tag = _volume_binding_authentication_tag(request, final_spec, dispatch_key, nonce, expires)
    with _VOLUME_BINDING_RECEIPT_LOCK:
        _prune_volume_binding_receipts(issued)
        if len(_ISSUED_VOLUME_BINDING_RECEIPTS) >= _MAX_ISSUED_VOLUME_BINDING_RECEIPTS:
            raise StateError("volume binding receipt capacity is exhausted")
        _ISSUED_VOLUME_BINDING_RECEIPTS[nonce] = (tag, expires)
    return _VolumeBindingReceipt(nonce, expires, tag)


def _prune_volume_binding_receipts(now_ns: int, *, preserve_nonce: str | None = None) -> None:
    for nonce, (_, expires) in tuple(_ISSUED_VOLUME_BINDING_RECEIPTS.items()):
        if nonce != preserve_nonce and expires <= now_ns:
            del _ISSUED_VOLUME_BINDING_RECEIPTS[nonce]


def _consume_volume_binding_receipt(
    receipt: _VolumeBindingReceipt | None,
    request: ResolvedRunRequest,
    final_spec: RunSpec,
    dispatch_key: DispatchKey,
    *,
    now_ns: int | None = None,
) -> None:
    if not isinstance(receipt, _VolumeBindingReceipt):
        raise StateError("volume binding requires a verifier-issued receipt")
    now = time.monotonic_ns() if now_ns is None else now_ns
    if type(now) is not int or now < 0:
        raise StateError("volume binding receipt clock is invalid")
    expected = _volume_binding_authentication_tag(
        request,
        final_spec,
        dispatch_key,
        receipt.issuer_nonce,
        receipt.expires_at_monotonic_ns,
    )
    with _VOLUME_BINDING_RECEIPT_LOCK:
        _prune_volume_binding_receipts(now, preserve_nonce=receipt.issuer_nonce)
        registered = _ISSUED_VOLUME_BINDING_RECEIPTS.pop(receipt.issuer_nonce, None)
    if (
        registered is None
        or not hmac.compare_digest(receipt.authentication_tag, expected)
        or not hmac.compare_digest(registered[0], receipt.authentication_tag)
    ):
        raise StateError("volume binding receipt could not be verified")
    if now >= receipt.expires_at_monotonic_ns:
        raise StateError("volume binding receipt has expired")


def _run_request_authentication_tag(
    request: ResolvedRunRequest,
    *,
    stage: RunRequestProvenanceStage,
    issuer_nonce: str,
) -> str:
    payload = {
        "stage": stage.value,
        "nonce": issuer_nonce,
        "logical_subject": run_request_subject_digest(request),
        "attachment_subject": _attachment_subject_digest(request),
        "attachments_bound": request.attachments_bound,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hmac.new(_RUN_REQUEST_AUTHENTICATION_KEY, encoded, hashlib.sha256).hexdigest()


def _issue_run_request_provenance(
    request: ResolvedRunRequest,
    stage: RunRequestProvenanceStage,
) -> ResolvedRunRequest:
    nonce = secrets.token_hex(32)
    provenance = RunRequestProvenance(
        stage,
        nonce,
        _run_request_authentication_tag(request, stage=stage, issuer_nonce=nonce),
    )
    return replace(request, provenance=provenance)


def _require_run_request_provenance(request: ResolvedRunRequest) -> None:
    provenance = request.provenance
    expected_stage = RunRequestProvenanceStage.BOUND if request.attachments_bound else RunRequestProvenanceStage.LOGICAL
    if not isinstance(provenance, RunRequestProvenance) or provenance.stage is not expected_stage:
        raise RuntimePreflightError(
            CapabilityErrorCategory.REPORT_PROVENANCE,
            "resolved run request was not issued by the runtime resolver",
        )
    expected_tag = _run_request_authentication_tag(
        request,
        stage=provenance.stage,
        issuer_nonce=provenance.issuer_nonce,
    )
    if not hmac.compare_digest(provenance.authentication_tag, expected_tag):
        raise RuntimePreflightError(
            CapabilityErrorCategory.REPORT_PROVENANCE,
            "resolved run request provenance could not be verified",
        )


def _parse_creation_receipt(raw: Any) -> _CreationReceipt:
    if not isinstance(raw, Mapping):
        raise StateError("runtime adapter returned an invalid creation receipt")
    name = raw.get("name")
    run_id = raw.get("run_id")
    raw_backend = raw.get("backend")
    status = raw.get("status")
    if (
        not isinstance(name, str)
        or _RECEIPT_NAME_RE.fullmatch(name) is None
        or not isinstance(run_id, str)
        or status != "running"
    ):
        raise StateError("runtime adapter returned an invalid creation receipt")
    parsed_run_id: uuid.UUID | None = None
    try:
        parsed_run_id = uuid.UUID(run_id)
    except (AttributeError, TypeError, ValueError):
        pass
    if parsed_run_id is None or str(parsed_run_id) != run_id:
        raise StateError("runtime adapter returned an invalid creation receipt")
    backend: RuntimeBackend | None = None
    try:
        backend = RuntimeBackend(raw_backend)
    except (TypeError, ValueError):
        pass
    if backend is None:
        raise StateError("runtime adapter returned an invalid creation receipt")
    dispatch_key = DispatchKey(RuntimeKind.CLOUD_IMAGE, backend)
    return _CreationReceipt(name, run_id, dispatch_key, status)


def _validate_resolved_run_network(dispatch_key: DispatchKey, network: str | None) -> None:
    if (
        dispatch_key.backend is RuntimeBackend.LIBVIRT_HVF
        and network is not None
        and network not in {"none", "default"}
    ):
        raise StateError("libvirt-hvf supports only none or default networking")


def resolve_run_request(
    spec: RunSpec,
    *,
    runtime_kind: RuntimeKind = RuntimeKind.CLOUD_IMAGE,
    requested_backend: str = "auto",
    require_volume_binding: bool = False,
    volume_intents: tuple[RunVolumeIntent, ...] | None = None,
) -> ResolvedRunRequest:
    """Resolve a typed create request without backend or state side effects."""

    if not isinstance(runtime_kind, RuntimeKind):
        raise TypeError("run resolver requires a RuntimeKind")
    if runtime_kind is RuntimeKind.OCI_ROOT:
        raise RuntimeCapabilityError(
            RuntimeOperation.RUN,
            DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.KVM),
        )
    if not isinstance(spec, RunSpec):
        raise TypeError("run resolver requires a RunSpec")
    if spec.volumes:
        raise StateError("physical volume attachments require the private project volume binder")
    if type(require_volume_binding) is not bool:
        raise TypeError("volume binding requirement must be a boolean")
    frozen_cloud_init = snapshot_cloud_init(spec.cloud_init)
    resolved_spec = spec if frozen_cloud_init is spec.cloud_init else replace(spec, cloud_init=frozen_cloud_init)
    resolved_intents = () if volume_intents is None else volume_intents
    backend = RuntimeBackend(platforms.select_backend(resolved_spec.stack.base.arch, requested=requested_backend))
    dispatch_key = DispatchKey(RuntimeKind.CLOUD_IMAGE, backend)
    _validate_resolved_run_network(dispatch_key, resolved_spec.network)
    if resolved_spec.host_shares and backend is not RuntimeBackend.KVM:
        raise StateError("host directory binds require the conventional Linux KVM cloud-image backend")
    request = ResolvedRunRequest(
        dispatch_key=dispatch_key,
        spec=resolved_spec,
        volume_intents=resolved_intents,
        attachments_bound=not require_volume_binding,
    )
    stage = RunRequestProvenanceStage.BOUND if request.attachments_bound else RunRequestProvenanceStage.LOGICAL
    return _issue_run_request_provenance(request, stage)


def preflight_run_request(
    request: ResolvedRunRequest,
    *,
    host: platforms.HostPlatform | None = None,
    now_ns: int | None = None,
) -> PreflightReport:
    """Return one successful, short-lived report bound to logical create intent."""

    if not isinstance(request, ResolvedRunRequest):
        raise TypeError("run preflight requires a ResolvedRunRequest")
    _require_run_request_provenance(request)
    _validate_resolved_run_network(request.dispatch_key, request.spec.network)
    if request.spec.host_shares:
        for share in request.spec.host_shares:
            share.validate_source()
        kvm.preflight_host_share_support(read_only=any(share.read_only for share in request.spec.host_shares))
    profile = platforms.capability_profile(
        request.dispatch_key,
        RuntimeOperation.RUN,
        network=request.spec.network,
    )
    report = platforms.evaluate_capability_profile(
        profile,
        subject_digest=run_request_subject_digest(request),
        arch=request.spec.stack.base.arch,
        host=host,
        now_ns=now_ns,
    )
    if not report.successful:
        failed = next(item for item in report.checks if not item.passed)
        raise RuntimePreflightError(
            failed.error_category or CapabilityErrorCategory.CHECK_FAILED,
            failed.remediation or "runtime capability preflight failed",
            report=report,
            capability_id=failed.capability_id,
        )
    return report


def preflight_run_capabilities(
    arch: str,
    *,
    requested_backend: str = "auto",
    network: str | None = None,
    host: platforms.HostPlatform | None = None,
) -> DispatchKey:
    """Read-only early gate used before a remote image pull mutates local storage.

    ``network=None`` intentionally selects the host/tool-only profile for
    Compose, where the exact service network is resolved later but still
    before project volume or runtime mutation. Direct run callers pass the
    exact requested network.
    """

    resolved_host = host or platforms.detect_host()
    backend = RuntimeBackend(platforms.select_backend(arch, host=resolved_host, requested=requested_backend))
    key = DispatchKey(RuntimeKind.CLOUD_IMAGE, backend)
    _validate_resolved_run_network(key, network)
    profile = platforms.capability_profile(key, RuntimeOperation.RUN, network=network)
    raw_subject = f"early-run:{profile.profile_id}:{arch}:{network}".encode()
    report = platforms.evaluate_capability_profile(
        profile,
        subject_digest="sha256:" + hashlib.sha256(raw_subject).hexdigest(),
        arch=arch,
        host=resolved_host,
        purpose=PreflightReportPurpose.DISCOVERY,
    )
    if not report.successful:
        failed = next(item for item in report.checks if not item.passed)
        raise RuntimePreflightError(
            failed.error_category or CapabilityErrorCategory.CHECK_FAILED,
            failed.remediation or "runtime capability preflight failed",
            report=report,
            capability_id=failed.capability_id,
        )
    return key


def require_run_preflight(
    request: ResolvedRunRequest,
    report: PreflightReport | None,
    *,
    now_ns: int | None = None,
) -> None:
    """Fail before mutation unless ``report`` matches current request/profile/freshness."""

    if not isinstance(request, ResolvedRunRequest):
        raise TypeError("run preflight validation requires a ResolvedRunRequest")
    if not isinstance(report, PreflightReport):
        raise RuntimePreflightError(
            CapabilityErrorCategory.REPORT_PROVENANCE,
            "run requires an issuer-authenticated preflight report",
        )
    _require_run_request_provenance(request)
    current_profile = platforms.capability_profile(
        request.dispatch_key,
        RuntimeOperation.RUN,
        network=request.spec.network,
    )
    platforms.consume_capability_report(
        report,
        expected_profile=current_profile,
        expected_subject_digest=run_request_subject_digest(request),
        now_ns=now_ns,
    )


def bind_run_request_volumes(
    request: ResolvedRunRequest,
    final_spec: RunSpec,
    *,
    dispatch_key: DispatchKey,
    receipt: _VolumeBindingReceipt | None = None,
) -> ResolvedRunRequest:
    """Bind prepared physical volumes without changing any logical run input."""

    if not isinstance(request, ResolvedRunRequest) or not isinstance(final_spec, RunSpec):
        raise TypeError("volume binding requires a resolved request and final RunSpec")
    _require_run_request_provenance(request)
    if request.attachments_bound:
        raise StateError("volume binding requires an unbound logical request")
    if not isinstance(dispatch_key, DispatchKey) or dispatch_key != request.dispatch_key:
        raise StateError("prepared run request changed its dispatch identity")
    if not isinstance(final_spec.volumes, tuple) or not all(
        isinstance(volume, VolumeAttachment) for volume in final_spec.volumes
    ):
        raise StateError("prepared volume attachments are invalid")
    try:
        final_intents = tuple(
            RunVolumeIntent(volume.name, volume.mount_path, volume.filesystem, volume.read_only)
            for volume in final_spec.volumes
        )
    except (AttributeError, TypeError, ValueError):
        raise StateError("prepared volume attachments are invalid") from None
    if final_intents != request.volume_intents:
        raise StateError("prepared volume attachments changed logical volume intent")
    backend = request.dispatch_key.backend
    sources_match = all(
        (volume.backend_name is not None if backend.is_lima else volume.host_path is not None)
        for volume in final_spec.volumes
    )
    if not sources_match:
        raise StateError("prepared volume attachment source does not match resolved backend")
    logical = request.spec
    unchanged = (
        logical.name == final_spec.name
        and logical.stack == final_spec.stack
        and logical.memory_mib == final_spec.memory_mib
        and logical.vcpus == final_spec.vcpus
        and logical.network == final_spec.network
        and logical.writable_overlay == final_spec.writable_overlay
        and logical.seed == final_spec.seed
        and logical.ports == final_spec.ports
        and logical.host_shares == final_spec.host_shares
        and logical.environment == final_spec.environment
        and logical.cloud_init is final_spec.cloud_init
    )
    if not unchanged:
        raise StateError("prepared volume binding changed immutable run inputs")
    _consume_volume_binding_receipt(receipt, request, final_spec, dispatch_key)
    bound = ResolvedRunRequest(
        dispatch_key=request.dispatch_key,
        spec=final_spec,
        volume_intents=request.volume_intents,
        attachments_bound=True,
    )
    return _issue_run_request_provenance(bound, RunRequestProvenanceStage.BOUND)


def run(
    request: ResolvedRunRequest,
    *,
    preflight: PreflightReport | None = None,
    roots: StatePaths | None = None,
) -> RunResult:
    """Create one VM through the exact already-resolved backend adapter.

    A successful report is consumed before state-root initialization or adapter
    entry. Direct cloud compatibility APIs retain their historical behavior.
    """

    if not isinstance(request, ResolvedRunRequest):
        raise TypeError("runtime run requires a ResolvedRunRequest")
    _require_run_request_provenance(request)
    resolved_roots = roots or state.resolve_roots()
    require_run_preflight(request, preflight)
    if request.spec.host_shares:
        cloud_runtime._validate_host_share_paths(
            request.spec.host_shares,
            resolved_roots,
            (request.spec.stack.base.local_path, *(layer.local_path for layer in request.spec.stack.layers)),
        )
        kvm.preflight_host_share_support(read_only=any(share.read_only for share in request.spec.host_shares))
    resolved_roots = state.init_resolved_roots(resolved_roots)
    if not request.attachments_bound:
        return _run_with_named_volumes(request, resolved_roots)
    return _run_bound_request(request, resolved_roots)


def _run_with_named_volumes(request: ResolvedRunRequest, roots: StatePaths) -> RunResult:
    from . import named_volumes

    reservation_id = "pending-" + secrets.token_hex(32)
    attachments = named_volumes.reserve_named_volumes(
        roots,
        name=request.spec.name,
        run_id=reservation_id,
        backend=request.dispatch_key.backend.value,
        intents=request.volume_intents,
    )
    try:
        final_spec = replace(request.spec, volumes=attachments)
        receipt = _issue_volume_binding_receipt(
            request,
            final_spec,
            dispatch_key=request.dispatch_key,
            _authority=_PROJECT_VOLUME_BINDING_AUTHORITY,
        )
        bound = bind_run_request_volumes(request, final_spec, dispatch_key=request.dispatch_key, receipt=receipt)
        result = _run_bound_request(bound, roots)
        named_volumes.bind_named_volume_reservations(
            roots,
            name=request.spec.name,
            reservation_id=reservation_id,
            run_id=result.record.run_id,
        )
        return result
    except BaseException:
        # An adapter can commit a failed/uncertain run before raising. Such a
        # run still owns its disks until rm, just like a stopped VM.
        if state.run_entry_present_or_ambiguous(roots, request.spec.name):
            current = state.read_run_ledger_snapshot(roots, request.spec.name)
            try:
                named_volumes.bind_named_volume_reservations(
                    roots,
                    name=request.spec.name,
                    reservation_id=reservation_id,
                    run_id=current.record.run_id,
                )
            except StateError:
                named_volumes.release_named_volume_reservations(
                    roots,
                    name=request.spec.name,
                    run_id=reservation_id,
                )
        else:
            named_volumes.release_named_volume_reservations(roots, name=request.spec.name, run_id=reservation_id)
        raise


def _run_bound_request(request: ResolvedRunRequest, resolved_roots: StatePaths) -> RunResult:
    if request.dispatch_key.backend.is_lima:
        raw_result = lima.run(request.spec, roots=resolved_roots, backend=request.dispatch_key.backend)
    else:
        profile = platforms.resolve_domain_profile(
            request.dispatch_key.backend.value,
            request.spec.stack.base.arch,
        )
        raw_result = cloud_runtime.run(request.spec, roots=resolved_roots, profile=profile)

    receipt = _parse_creation_receipt(raw_result)
    if receipt.name != request.spec.name or receipt.dispatch_key != request.dispatch_key:
        raise StateError("runtime adapter creation receipt does not match resolved request")
    snapshot = state.read_run_ledger_snapshot(resolved_roots, request.spec.name)
    if (
        snapshot.record.name != receipt.name
        or snapshot.record.run_id != receipt.run_id
        or snapshot.record.dispatch_key != receipt.dispatch_key
    ):
        raise StateError("created run ledger identity does not match resolved request")
    status = snapshot.state.get("status")
    if status != receipt.status:
        raise StateError("created run ledger did not reach running status")
    guest_ip = snapshot.state.get("guest_ip")
    try:
        return RunResult(
            record=snapshot.record,
            status=status,
            ready=True,
            attachment_mode=RunAttachmentMode.DETACHED,
            guest_ip=guest_ip,
        )
    except (TypeError, ValueError):
        raise StateError("created run ledger has invalid result fields") from None


def resolve_existing_run(
    name: str,
    *,
    roots: StatePaths | None = None,
    _observation_budget: state.RunObservationWaitBudget | None = None,
) -> ExistingRunRecord:
    """Resolve a run exclusively from its validated durable owner and state ledgers."""
    resolved_roots = roots or state.resolve_roots()
    if _observation_budget is None:
        return state.read_run_dispatch_record(resolved_roots, name)
    return state.read_run_dispatch_record(resolved_roots, name, observation_budget=_observation_budget)


def preflight_existing_record(
    record: ExistingRunRecord,
    operation: RuntimeOperation,
    *,
    roots: StatePaths | None = None,
    host: platforms.HostPlatform | None = None,
    now_ns: int | None = None,
    _observation_budget: state.RunObservationWaitBudget | None = None,
) -> PreflightReport:
    """Issue one authenticated operation report bound to an exact run record."""

    if not isinstance(record, ExistingRunRecord) or not isinstance(operation, RuntimeOperation):
        raise TypeError("existing run preflight requires a record and operation")
    profile = platforms.capability_profile(record.dispatch_key, operation)
    native_host_config = None
    if record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ) and any(
        requirement.capability_id.startswith("tool.") for requirement in profile.requirements
    ):
        if (
            operation in {RuntimeOperation.RECONCILE, RuntimeOperation.EXEC, RuntimeOperation.SHELL}
            and _observation_budget is None
        ):
            _observation_budget = state.RunObservationWaitBudget()
        native_host_config = _native_vz_adapter().host_config_for_run(
            roots or state.resolve_roots(),
            record.name,
            expected_record=record,
            _observation_budget=_observation_budget,
            removal=operation is RuntimeOperation.RM,
        )
    report = platforms.evaluate_capability_profile(
        profile,
        subject_digest=existing_record_subject_digest(record),
        host=host,
        now_ns=now_ns,
        native_host_config=native_host_config,
        _observation_budget=_observation_budget,
    )
    if not report.successful:
        failed = next(item for item in report.checks if not item.passed)
        raise RuntimePreflightError(
            failed.error_category or CapabilityErrorCategory.CHECK_FAILED,
            failed.remediation or "runtime capability preflight failed",
            report=report,
            capability_id=failed.capability_id,
        )
    return report


def require_existing_preflight(
    record: ExistingRunRecord,
    operation: RuntimeOperation,
    report: PreflightReport | None,
    *,
    host: platforms.HostPlatform | None = None,
    now_ns: int | None = None,
) -> None:
    """Authenticate and consume one report for an exact record operation."""

    if not isinstance(record, ExistingRunRecord) or not isinstance(operation, RuntimeOperation):
        raise TypeError("existing run preflight validation requires a record and operation")
    if not isinstance(report, PreflightReport):
        raise RuntimePreflightError(
            CapabilityErrorCategory.REPORT_PROVENANCE,
            "existing run operation requires an issuer-authenticated preflight report",
        )
    platforms.consume_capability_report(
        report,
        expected_profile=platforms.capability_profile(record.dispatch_key, operation),
        expected_subject_digest=existing_record_subject_digest(record),
        host=host,
        now_ns=now_ns,
    )


def _adapter_for(record: ExistingRunRecord, operation: RuntimeOperation) -> Any:
    if record.dispatch_key.runtime_kind is RuntimeKind.OCI_ROOT:
        if record.dispatch_key.backend is RuntimeBackend.LIMA_VZ:
            if operation in {
                RuntimeOperation.START,
                RuntimeOperation.STOP,
                RuntimeOperation.RM,
                RuntimeOperation.RECONCILE,
                RuntimeOperation.EXEC,
                RuntimeOperation.SHELL,
            }:
                return _native_vz_adapter()
            raise RuntimeCapabilityError(operation, record.dispatch_key)
        if operation is RuntimeOperation.EXEC:
            from . import oci_exec_session

            return oci_exec_session
        if operation in {RuntimeOperation.STOP, RuntimeOperation.RM}:
            return _oci_adapter()
        raise RuntimeCapabilityError(operation, record.dispatch_key)
    if record.dispatch_key.backend.is_lima:
        return lima
    return cloud_runtime


def _oci_adapter() -> Any:
    # The private launcher owns host/BOOT preflight and never accepts cloud RunSpec.
    from . import oci_run_adapter

    return oci_run_adapter


def _native_vz_adapter() -> Any:
    from . import vz_native_runtime

    return vz_native_runtime


def run_local_oci(request: LocalOCIRunRequest, *, roots: StatePaths) -> Any:
    """Enter the distinct typed local-image launcher, with its own host preflight."""
    if not isinstance(request, LocalOCIRunRequest) or not isinstance(roots, StatePaths):
        raise TypeError("local OCI create requires a typed request and state paths")
    if request.backend == platforms.BACKEND_LIMA_QEMU_OCI:
        from . import experimental_oci_vm

        return experimental_oci_vm.run(roots, request)
    from .oci_rejection import rejection_phase

    with rejection_phase("pre-worker-host"):
        adapter = _native_vz_adapter() if request.backend == platforms.BACKEND_LIMA else _oci_adapter()
        platforms.capability_profile(
            request.dispatch_key,
            RuntimeOperation.RUN,
            network=request.network.mode if request.network.enabled else None,
        )
    result = adapter.run_local_oci(roots, request)
    if (
        not isinstance(result.record, ExistingRunRecord)
        or result.record.name != request.name
        or result.record.dispatch_key != request.dispatch_key
    ):
        raise StateError("OCI adapter returned an invalid run identity")
    _revalidate_bound_record(result.record, roots)
    return result


def _revalidate_bound_record(
    record: ExistingRunRecord,
    roots: StatePaths,
    *,
    _observation_budget: state.RunObservationWaitBudget | None = None,
) -> None:
    current = resolve_existing_run(record.name, roots=roots, _observation_budget=_observation_budget)
    if current != record:
        raise StateError("run ledger changed during dispatch")


def _preflight_existing_adapter(
    record: ExistingRunRecord,
    operation: RuntimeOperation,
    roots: StatePaths,
    *,
    _observation_budget: state.RunObservationWaitBudget | None = None,
) -> Any:
    report = preflight_existing_record(record, operation, roots=roots, _observation_budget=_observation_budget)
    adapter = _adapter_for(record, operation)
    _revalidate_bound_record(record, roots, _observation_budget=_observation_budget)
    require_existing_preflight(record, operation, report)
    return adapter


def _require_expected_identity(record: ExistingRunRecord, expected_identity: ExpectedRunIdentity | None) -> None:
    if expected_identity is None:
        return
    if not isinstance(expected_identity, ExpectedRunIdentity):
        raise StateError("invalid expected run identity")
    if (
        record.name != expected_identity.name
        or record.run_id != expected_identity.run_id
        or record.dispatch_key != expected_identity.dispatch_key
    ):
        raise StateError("run identity changed before lifecycle operation")


def _require_process_session(candidate: Any) -> ProcessSession:
    if not isinstance(candidate, ProcessSession):
        raise StateError("runtime adapter returned an invalid process session")
    return candidate


def _same_run_identity(left: ExistingRunRecord, right: ExistingRunRecord) -> bool:
    return left.name == right.name and left.run_id == right.run_id and left.dispatch_key == right.dispatch_key


@dataclass(frozen=True, slots=True)
class _NormalizedLifecycleOutcome:
    record: ExistingRunRecord
    previous_status: str
    previous_revision: int
    status: str
    revision: int
    warning_category: Any
    fallback_used: bool
    storage_policy: str | None
    retained_instance: str | None


def _normalize_lifecycle_outcome(candidate: object) -> _NormalizedLifecycleOutcome:
    normalized: _NormalizedLifecycleOutcome | None = None
    try:
        if type(candidate) is not _LifecycleAdapterOutcome:
            raise TypeError
        raw_record = candidate.record
        if type(raw_record) is not ExistingRunRecord:
            raise TypeError
        raw_key = raw_record.dispatch_key
        if (
            type(raw_record.name) is not str
            or type(raw_record.run_id) is not str
            or type(raw_record.state_schema_version) is not int
            or type(raw_key) is not DispatchKey
            or type(raw_key.runtime_kind) is not RuntimeKind
            or type(raw_key.backend) is not RuntimeBackend
        ):
            raise TypeError
        clean_record = ExistingRunRecord(
            raw_record.name,
            raw_record.run_id,
            raw_record.state_schema_version,
            DispatchKey(raw_key.runtime_kind, raw_key.backend),
        )
        previous_status = candidate.previous_status
        previous_revision = candidate.previous_revision
        current_status = candidate.status
        revision = candidate.revision
        warning_category = candidate.warning_category
        fallback_used = candidate.fallback_used
        authentication_tag = candidate.authentication_tag
        storage_policy = candidate.storage_policy
        retained_instance = candidate.retained_instance
        if (
            type(previous_status) is not str
            or type(previous_revision) is not int
            or previous_revision < 0
            or type(current_status) is not str
            or type(revision) is not int
            or revision < 0
            or type(fallback_used) is not bool
            or type(authentication_tag) is not bytes
            or len(authentication_tag) != 32
            or not (
                warning_category is None
                or warning_category is LifecycleWarningCategory.FORCED_SHUTDOWN
                or warning_category is LifecycleWarningCategory.BACKEND_RECONCILED
            )
        ):
            raise TypeError
        expected_tag = _lifecycle_outcome_authentication_tag(
            clean_record,
            previous_status,
            previous_revision,
            current_status,
            revision,
            warning_category,
            fallback_used,
            storage_policy,
            retained_instance,
        )
        if not hmac.compare_digest(authentication_tag, expected_tag):
            raise ValueError
        normalized = _NormalizedLifecycleOutcome(
            clean_record,
            previous_status,
            previous_revision,
            current_status,
            revision,
            warning_category,
            fallback_used,
            storage_policy,
            retained_instance,
        )
    except Exception:
        pass
    if normalized is None:
        raise StateError("runtime adapter returned an invalid lifecycle receipt")
    return normalized


def _validate_lifecycle_source(operation: RuntimeOperation, status: object) -> None:
    allowed_sources = {
        RuntimeOperation.START: ALLOWED_RUNTIME_STATUSES[RuntimeKind.CLOUD_IMAGE],
        RuntimeOperation.STOP: ALLOWED_RUNTIME_STATUSES[RuntimeKind.CLOUD_IMAGE],
        RuntimeOperation.RM: ALLOWED_RUNTIME_STATUSES[RuntimeKind.CLOUD_IMAGE],
    }[operation]
    if type(status) is not str or status not in allowed_sources:
        raise StateError("runtime lifecycle operation has an invalid source status")


def _dispatch_lifecycle(
    name: str,
    operation: RuntimeOperation,
    *,
    roots: StatePaths | None,
    expected_identity: ExpectedRunIdentity | None,
    volumes: bool = False,
) -> LifecycleResult:
    resolved_roots = roots or state.resolve_roots()
    before = state.read_run_ledger_snapshot(resolved_roots, name)
    record = before.record
    _require_expected_identity(record, expected_identity)
    if record.dispatch_key.runtime_kind is RuntimeKind.OCI_ROOT:
        if operation is RuntimeOperation.RM and volumes:
            raise StateError("OCI-root rm --volumes is unavailable; root retention follows the owned run policy")
        adapter = _preflight_existing_adapter(record, operation, resolved_roots)
        if operation is RuntimeOperation.START and record.dispatch_key.backend is RuntimeBackend.LIMA_VZ:
            return adapter.start_oci_run(resolved_roots, name, expected_record=record)
        if operation is RuntimeOperation.STOP:
            return adapter.stop_oci_run(resolved_roots, name, expected_record=record)
        if operation is RuntimeOperation.RM:
            return adapter.rm_oci_run(resolved_roots, name, expected_record=record)
        raise RuntimeCapabilityError(operation, record.dispatch_key)
    previous_status = before.state.get("status")
    previous_revision = state.lifecycle_revision(before)
    _validate_lifecycle_source(operation, previous_status)
    # The durable status alone cannot prove a no-op: Lima or libvirt may need
    # backend reconciliation even when the final status is unchanged.  At the
    # saturated revision, reject every lifecycle operation before preflight or
    # adapter entry rather than risk an external effect that cannot be recorded.
    if previous_revision == 2**63 - 1:
        raise StateError("lifecycle revision cannot be incremented")
    adapter = _preflight_existing_adapter(record, operation, resolved_roots)
    # Rebind after the one-use preflight is consumed, then pin a complete
    # snapshot. This closes swaps that happen after the adapter selection read
    # but before the adapter acquires its mutation lock.
    _revalidate_bound_record(record, resolved_roots)
    bound = state.read_run_ledger_snapshot(resolved_roots, name)
    if bound.record != record or bound.state != before.state:
        raise StateError("run ledger changed during dispatch")
    if operation is RuntimeOperation.START:
        from .named_volumes import validate_named_volume_reservations

        validate_named_volume_reservations(resolved_roots, name=name, run_id=record.run_id)
        raw = adapter.start(
            name,
            roots=resolved_roots,
            _expected_record=record,
            _expected_snapshot=bound,
        )
    elif operation is RuntimeOperation.STOP:
        raw = adapter.stop(
            name,
            roots=resolved_roots,
            _expected_record=record,
            _expected_snapshot=bound,
        )
    else:
        raw = adapter.rm(
            name,
            roots=resolved_roots,
            volumes=volumes,
            _expected_record=record,
            _expected_snapshot=bound,
        )
    raw = _normalize_lifecycle_outcome(raw)
    if not _same_run_identity(raw.record, record):
        raise StateError("runtime adapter lifecycle receipt changed run identity")
    if raw.record.state_schema_version not in {record.state_schema_version, 2}:
        raise StateError("runtime adapter lifecycle receipt changed state schema")
    valid_transition = (
        operation is RuntimeOperation.START
        and (raw.previous_status, raw.status) in {("stopped", "running"), ("running", "running")}
        or operation is RuntimeOperation.STOP
        and (
            raw.previous_status != "removed"
            and raw.status == "stopped"
            or (raw.previous_status, raw.status) in {("stopped", "stopped"), ("removed", "removed")}
        )
        or operation is RuntimeOperation.RM
        and raw.status == "removed"
    )
    if not valid_transition:
        raise StateError("runtime adapter lifecycle receipt has an invalid terminal status")
    if (raw.previous_status, raw.previous_revision) != (previous_status, previous_revision):
        raise StateError("runtime adapter lifecycle receipt does not match the bound state")
    # A repeated rm can re-archive surviving owned root bytes without changing
    # terminal status; purge is not the only legitimate one-revision rewrite.
    deletion_rewrite = (
        operation is RuntimeOperation.RM
        and previous_status == "removed"
        and raw.status == "removed"
        and raw.revision == previous_revision + 1
    )
    backend_reconciled = (
        raw.warning_category is LifecycleWarningCategory.BACKEND_RECONCILED
        and operation in {RuntimeOperation.START, RuntimeOperation.STOP}
        and raw.status == previous_status
        and raw.revision > previous_revision
    )
    if raw.warning_category is LifecycleWarningCategory.BACKEND_RECONCILED and not backend_reconciled:
        raise StateError("runtime adapter lifecycle receipt has invalid recovery metadata")
    if raw.status == previous_status:
        revision_valid = raw.revision == previous_revision or deletion_rewrite or backend_reconciled
    else:
        revision_valid = (
            raw.revision > previous_revision and raw.warning_category is not LifecycleWarningCategory.BACKEND_RECONCILED
        )
    if not revision_valid:
        raise StateError("runtime adapter lifecycle receipt has an invalid revision")
    if raw.fallback_used and operation is not RuntimeOperation.STOP:
        raise StateError("runtime adapter lifecycle receipt has invalid fallback metadata")

    removed_tree = operation is RuntimeOperation.RM and volumes
    if removed_tree:
        if state.run_entry_present_or_ambiguous(resolved_roots, name):
            raise StateError("removed run ledger is still present")
    else:
        after = state.read_run_ledger_snapshot(resolved_roots, name)
        if (
            after.record != raw.record
            or after.state.get("status") != raw.status
            or state.lifecycle_revision(after) != raw.revision
        ):
            raise StateError("runtime adapter lifecycle receipt does not match durable state")
    try:
        return LifecycleResult(
            raw.record,
            operation,
            previous_status,
            raw.status,
            LifecycleCursor(raw.record, raw.revision),
            raw.warning_category,
            raw.fallback_used,
            raw.storage_policy,
            raw.retained_instance,
        )
    except (TypeError, ValueError):
        raise StateError("runtime adapter returned an invalid lifecycle receipt") from None


def exec(
    name: str,
    argv: Sequence[str],
    *,
    roots: StatePaths | None = None,
    expected_identity: ExpectedRunIdentity | None = None,
    completion_record: str | None = None,
    timeout_ms: int | None = None,
    _observation_budget: state.RunObservationWaitBudget | None = None,
) -> ProcessSession:
    request = ExecRequest.from_argv(argv, timeout_ms=timeout_ms)
    resolved_roots = roots or state.resolve_roots()
    if _observation_budget is None:
        _observation_budget = state.RunObservationWaitBudget()
    record = resolve_existing_run(name, roots=resolved_roots, _observation_budget=_observation_budget)
    _require_expected_identity(record, expected_identity)
    if request.timeout_ms is not None and record.dispatch_key.runtime_kind is not RuntimeKind.OCI_ROOT:
        raise StateError("exec --timeout requires the OCI-root runtime")
    if completion_record is not None:
        if record.dispatch_key.backend is RuntimeBackend.LIMA_VZ:
            raise StateError("native VZ exec does not emit KVM monitor completion records; omit --completion-record")
        from .oci_exec_control import validate_exec_request
        from .oci_exec_record import OCIExecRecordWriter
        from .oci_exec_session import OCIExecRecordingError, effective_exec_timeout_ms

        validate_exec_request(request.argv, effective_exec_timeout_ms(request))
        if record.dispatch_key.runtime_kind is not RuntimeKind.OCI_ROOT:
            raise StateError("OCI exec completion records require the OCI-root runtime")
        adapter = _preflight_existing_adapter(record, RuntimeOperation.EXEC, resolved_roots)
        writer = None
        recording_error = None
        try:
            writer = OCIExecRecordWriter.reserve(completion_record, managed_state=resolved_roots.state)
        except Exception:
            recording_error = OCIExecRecordingError("pre-ack", None)
        if recording_error is not None:
            raise recording_error
        session = None
        try:
            _revalidate_bound_record(record, resolved_roots)
            session = adapter.exec_session(
                name,
                request,
                roots=resolved_roots,
                _expected_record=record,
                _record_writer=writer,
            )
            return _require_process_session(session)
        except BaseException:
            if session is not None:
                try:
                    session.close()
                except BaseException:
                    pass
            try:
                writer.close()
            except BaseException:
                pass
            raise
    if record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ):
        adapter = _preflight_existing_adapter(
            record,
            RuntimeOperation.EXEC,
            resolved_roots,
            _observation_budget=_observation_budget,
        )
        return _require_process_session(
            adapter.exec_session(
                name,
                request,
                roots=resolved_roots,
                _expected_record=record,
                _observation_budget=_observation_budget,
            )
        )
    adapter = _preflight_existing_adapter(record, RuntimeOperation.EXEC, resolved_roots)
    return _require_process_session(
        adapter.exec_session(
            name,
            request,
            roots=resolved_roots,
            _expected_record=record,
        )
    )


def shell(
    name: str,
    *,
    roots: StatePaths | None = None,
    expected_identity: ExpectedRunIdentity | None = None,
    _observation_budget: state.RunObservationWaitBudget | None = None,
) -> ProcessSession:
    resolved_roots = roots or state.resolve_roots()
    if _observation_budget is None:
        _observation_budget = state.RunObservationWaitBudget()
    record = resolve_existing_run(name, roots=resolved_roots, _observation_budget=_observation_budget)
    _require_expected_identity(record, expected_identity)
    if record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ):
        adapter = _preflight_existing_adapter(
            record, RuntimeOperation.SHELL, resolved_roots, _observation_budget=_observation_budget
        )
        return _require_process_session(
            adapter.shell_session(
                name, roots=resolved_roots, _expected_record=record, _observation_budget=_observation_budget
            )
        )
    adapter = _preflight_existing_adapter(record, RuntimeOperation.SHELL, resolved_roots)
    return _require_process_session(
        adapter.shell_session(
            name,
            roots=resolved_roots,
            _expected_record=record,
        )
    )


EXPERIMENTAL_VZ_COMMIT = "PALIMPSEST_EXPERIMENTAL_VZ_COMMIT"


def commit(
    name: str,
    tag: str,
    *,
    roots: StatePaths | None = None,
    expected_identity: ExpectedRunIdentity | None = None,
) -> CommitResult:
    """Capture one exact cloud VM run through a typed, fail-closed receipt."""

    resolved_roots = roots or state.resolve_roots()
    state.validate_tag(tag)
    record = resolve_existing_run(name, roots=resolved_roots)
    _require_expected_identity(record, expected_identity)
    if (
        record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ)
        and os.environ.get(EXPERIMENTAL_VZ_COMMIT) == "1"
    ):
        # Not advertised: no capability profile exists for native VZ commit until a live
        # stop-capture-start proof is recorded, so the operator must opt in explicitly.
        adapter = _native_vz_adapter()
    else:
        adapter = _preflight_existing_adapter(record, RuntimeOperation.COMMIT, resolved_roots)
    raw = adapter.commit(
        name,
        tag,
        roots=resolved_roots,
        _expected_record=record,
    )
    expected_keys = {
        "tag",
        "digest",
        "size_bytes",
        "parent_digest",
        "base_image_digest",
        "source",
    }
    try:
        if type(raw) is not dict or set(raw) != expected_keys or raw["source"] != "commit":
            raise TypeError
        return CommitResult(
            record=record,
            tag=raw["tag"],
            digest=raw["digest"],
            size_bytes=raw["size_bytes"],
            parent_digest=raw["parent_digest"],
            base_image_digest=raw["base_image_digest"],
        )
    except (KeyError, TypeError, ValueError):
        raise StateError("runtime adapter returned an invalid commit receipt") from None


def start(
    name: str,
    *,
    roots: StatePaths | None = None,
    expected_identity: ExpectedRunIdentity | None = None,
) -> LifecycleResult:
    return _dispatch_lifecycle(
        name,
        RuntimeOperation.START,
        roots=roots,
        expected_identity=expected_identity,
    )


def stop(
    name: str,
    *,
    roots: StatePaths | None = None,
    expected_identity: ExpectedRunIdentity | None = None,
) -> LifecycleResult:
    return _dispatch_lifecycle(
        name,
        RuntimeOperation.STOP,
        roots=roots,
        expected_identity=expected_identity,
    )


def rm(
    name: str,
    *,
    volumes: bool = False,
    roots: StatePaths | None = None,
    expected_identity: ExpectedRunIdentity | None = None,
) -> LifecycleResult:
    return _dispatch_lifecycle(
        name,
        RuntimeOperation.RM,
        roots=roots,
        expected_identity=expected_identity,
        volumes=volumes,
    )


def inspect_run(name: str, *, roots: StatePaths | None = None) -> InspectRecord:
    """Return one state-only, allowlisted projection of a pinned ledger snapshot."""

    resolved_roots = roots or state.resolve_roots()
    snapshot = state.read_run_ledger_snapshot(resolved_roots, name)
    # This declarative lookup both records the state-only operation contract and
    # keeps unsupported runtime kinds fail-closed without probing the host.
    platforms.capability_profile(snapshot.record.dispatch_key, RuntimeOperation.INSPECT)
    try:
        return _project_inspect(snapshot)
    except (RecursionError, TypeError, ValueError):
        raise StateError("invalid run ledger") from None


def logs(
    name: str,
    *,
    roots: StatePaths | None = None,
    follow: bool = False,
    expected_identity: ExpectedRunIdentity | None = None,
) -> LogStream:
    resolved_roots = roots or state.resolve_roots()
    budget = state.RunObservationWaitBudget()
    # Legacy boot consoles must remain readable while their lifecycle holds the
    # run lock. This hint only selects that legacy reader, which independently
    # pins and revalidates the full immutable record before exposing any bytes.
    # Native authority always comes from a fresh locked read below.
    try:
        hint = resolve_existing_run(name, roots=resolved_roots)
    except StateError:
        if not state.run_entry_present_or_ambiguous(resolved_roots, name):
            raise
        hint = None
    if hint is not None and hint.dispatch_key != DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ):
        record = hint
    else:
        record = resolve_existing_run(name, roots=resolved_roots, _observation_budget=budget)
        if hint is not None and record != hint:
            raise StateError("run ledger changed during log routing")
    _require_expected_identity(record, expected_identity)
    platforms.capability_profile(record.dispatch_key, RuntimeOperation.LOGS)
    mode = LogMode.FOLLOW if follow else LogMode.SNAPSHOT
    if record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ):
        adapter = _native_vz_adapter()
        return log_stream.open_retained_console_stream(
            resolved_roots,
            record,
            mode,
            refresh=lambda observation_budget: adapter.refresh_logs(
                resolved_roots, name, expected_record=record, _observation_budget=observation_budget
            ),
            observation_budget=budget,
        )
    return log_stream.open_retained_console_stream(resolved_roots, record, mode)


def _optional_string(raw: Any, field: str) -> str | None:
    value = raw.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise StateError("run ledger contains an invalid public field")
    return value


def _optional_integer(raw: Any, field: str) -> int | None:
    value = raw.get(field)
    if value is None:
        return None
    if type(value) is not int:
        raise StateError("run ledger contains an invalid public field")
    return value


def _project_mapping_items(
    raw_items: Any,
    *,
    fields: Mapping[str, type],
    required: frozenset[str] = frozenset(),
) -> tuple[MappingProxyType[str, Any], ...]:
    if raw_items is None:
        return ()
    if not isinstance(raw_items, tuple):
        raise StateError("run ledger contains an invalid public collection")
    projected: list[MappingProxyType[str, Any]] = []
    for raw_item in raw_items:
        if not isinstance(raw_item, Mapping) or not required.issubset(raw_item):
            raise StateError("run ledger contains an invalid public collection")
        item: dict[str, Any] = {}
        for field, expected_type in fields.items():
            if field not in raw_item:
                continue
            value = raw_item[field]
            if expected_type in {int, bool}:
                valid = type(value) is expected_type
            else:
                valid = isinstance(value, expected_type)
            if not valid:
                raise StateError("run ledger contains an invalid public collection")
            item[field] = value
        projected.append(MappingProxyType(item))
    return tuple(projected)


def _committed_oci_domain_plan(snapshot: state.RunLedgerSnapshot) -> Any | None:
    """Parse a committed OCI plan from one snapshot without filesystem reads."""

    if snapshot.record.dispatch_key.runtime_kind is not RuntimeKind.OCI_ROOT:
        return None
    value = snapshot.state.get("oci_root_domain")
    if value is None:
        return None
    if not isinstance(value, Mapping) or set(value) != {"digest", "plan"}:
        raise StateError("OCI-root domain plan ledger is invalid")
    from .oci_root_kvm import OCIRootDomainPlan

    plan = OCIRootDomainPlan.from_dict(value["plan"])
    if value["digest"] != plan.digest or plan.run_id != snapshot.record.run_id or plan.run_name != snapshot.record.name:
        raise StateError("OCI-root domain plan ledger binding is invalid")
    return plan


def _inspect_ports(raw_ports: Any) -> tuple[InspectPort, ...]:
    return tuple(
        InspectPort(item["host_ip"], item["host_port"], item["guest_port"], item["protocol"])
        for item in _project_mapping_items(
            raw_ports,
            fields={"host_ip": str, "host_port": int, "guest_port": int, "protocol": str},
            required=frozenset({"host_ip", "host_port", "guest_port", "protocol"}),
        )
    )


def _native_vz_plan(snapshot: state.RunLedgerSnapshot) -> dict[str, Any] | None:
    if snapshot.record.dispatch_key != DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ):
        return None
    native = snapshot.state.get("vz_native")
    if native is None:
        return None
    if isinstance(native, Mapping) and "plan" not in native:
        if native.get("schema") != "palimpsest.vz-native-run.v1" or "plan_sha256" in native:
            raise StateError("native VZ pre-plan binding is invalid")
        return None
    try:
        plan = _native_vz_adapter().read_vz_plan(snapshot)
    except (ArtifactValidationError, KeyError, TypeError, ValueError) as error:
        raise StateError("native VZ committed plan is invalid") from error
    if plan.get("mode") not in ("dev", "prod") or plan.get("restart") not in ("no", "unless-stopped"):
        raise StateError("native VZ committed plan policy is invalid")
    return plan


def _project_summary(snapshot: state.RunLedgerSnapshot, *, stale: bool) -> RunSummary:
    """Build a deeply immutable public projection without host paths or raw ledger data."""

    raw = snapshot.state
    plan = _committed_oci_domain_plan(snapshot)
    _native_vz_plan(snapshot)
    base = raw.get("base")
    if base is not None and not isinstance(base, Mapping):
        raise StateError("run ledger contains an invalid public base")
    base_digest = _optional_string(raw, "base_digest")
    base_arch = _optional_string(raw, "base_arch")
    if base_digest is None and base is not None:
        base_digest = _optional_string(base, "digest")
    if base_arch is None and base is not None:
        base_arch = _optional_string(base, "arch")

    layers = _project_mapping_items(
        raw.get("layers", ()),
        fields={"digest": str, "target_dev": str},
        required=frozenset({"digest"}),
    )
    volumes = _project_mapping_items(
        raw.get("volumes", ()),
        fields={
            "name": str,
            "mount_path": str,
            "filesystem": str,
            "read_only": bool,
            "target_dev": str,
        },
        required=frozenset({"name"}),
    )
    ports = _project_mapping_items(
        raw.get("ports", ()),
        fields={"host_ip": str, "host_port": int, "guest_port": int, "protocol": str},
        required=frozenset({"host_ip", "host_port", "guest_port", "protocol"}),
    )

    guest_ip = _optional_string(raw, "guest_ip")
    memory_mib = _optional_integer(raw, "memory_mib")
    vcpus = _optional_integer(raw, "vcpus")
    network = _optional_string(raw, "network")
    if plan is not None:
        memory_mib = plan.memory_mib
        vcpus = plan.vcpus
        network = plan.network.mode
        ports = tuple(MappingProxyType(port.to_dict()) for port in plan.network.published_ports)
        guest_ip = OCI_NETWORK_GUEST_ADDRESS if plan.network.enabled else None

    raw_ssh = raw.get("ssh")
    if raw_ssh is not None:
        if not isinstance(raw_ssh, Mapping):
            raise StateError("run ledger contains an invalid public SSH endpoint")
        host = _optional_string(raw_ssh, "host")
        port = _optional_integer(raw_ssh, "port")
    else:
        host = _optional_string(raw, "ssh_host")
        port = _optional_integer(raw, "ssh_local_port")
    if host is None:
        host = guest_ip
    ssh = MappingProxyType({"host": host, "port": 22 if port is None else port})

    details = MappingProxyType(
        {
            "base_digest": "" if base_digest is None else base_digest,
            "base_arch": "" if base_arch is None else base_arch,
            "layers": layers,
            "memory_mib": memory_mib,
            "vcpus": vcpus,
            "network": network,
            "ports": ports,
            "volumes": volumes,
            "ssh": ssh,
            "guest_ip": guest_ip,
            "created_at": _optional_string(raw, "created_at"),
            "updated_at": _optional_string(raw, "updated_at"),
        }
    )
    status = raw.get("status")
    if not isinstance(status, str):
        raise StateError("run ledger contains an invalid status")
    return RunSummary(snapshot.record, status, details, stale=stale)


def _project_inspect(snapshot: state.RunLedgerSnapshot) -> InspectRecord:
    """Build typed inspect data from exact public fields of one snapshot."""

    raw = snapshot.state
    status = raw.get("status")
    if not isinstance(status, str):
        raise StateError("run ledger contains an invalid status")
    revision = _optional_integer(raw, "lifecycle_revision")
    lifecycle = InspectLifecycle(
        status=status,
        lifecycle_revision=0 if revision is None else revision,
        created_at=_optional_string(raw, "created_at"),
        updated_at=_optional_string(raw, "updated_at"),
    )

    if snapshot.record.dispatch_key.runtime_kind is RuntimeKind.OCI_ROOT:
        plan = _committed_oci_domain_plan(snapshot)
        detail = OCIRootInspectDetail(None, None, None, (), None)
        if plan is not None:
            guest_address = OCI_NETWORK_GUEST_ADDRESS if plan.network.enabled else None
            detail = OCIRootInspectDetail(
                memory_mib=plan.memory_mib,
                vcpus=plan.vcpus,
                network=plan.network.mode,
                ports=tuple(
                    InspectPort(port.host_ip, port.host_port, port.guest_port, port.protocol)
                    for port in plan.network.published_ports
                ),
                guest_ip=guest_address,
            )
        native_plan = _native_vz_plan(snapshot)
        if native_plan is not None:
            observed = raw.get("vz_status", {})
            if not isinstance(observed, Mapping):
                raise StateError("native VZ workload observation is invalid")
            main = observed.get("main", {})
            if not isinstance(main, Mapping):
                raise StateError("native VZ workload observation is invalid")
            detail = OCIRootInspectDetail(
                memory_mib=_optional_integer(raw, "memory_mib"),
                vcpus=_optional_integer(raw, "vcpus"),
                network=_optional_string(raw, "network"),
                ports=_inspect_ports(raw.get("ports", ())),
                guest_ip=_optional_string(raw, "guest_ip"),
                mode=native_plan["mode"],
                restart=native_plan["restart"],
                main_state=_optional_string(main, "state"),
                main_pid=_optional_integer(main, "pid"),
                main_exit_code=_optional_integer(main, "exit_code"),
                main_exit_signal=_optional_integer(main, "exit_signal"),
                main_oom_kill_count=_optional_integer(main, "oom_kill_count"),
                user_session_count=_optional_integer(observed, "user_session_count"),
                user_sessions_known=observed.get("user_sessions_known"),
            )
        return InspectRecord(schema_version=1, record=snapshot.record, lifecycle=lifecycle, detail=detail)
    base = raw.get("base")
    if base is not None and not isinstance(base, Mapping):
        raise StateError("run ledger contains an invalid public base")
    base_digest = _optional_string(raw, "base_digest")
    base_arch = _optional_string(raw, "base_arch")
    base_format = _optional_string(raw, "disk_format")
    if base is not None:
        if base_digest is None:
            base_digest = _optional_string(base, "digest")
        if base_arch is None:
            base_arch = _optional_string(base, "arch")
        if base_format is None:
            base_format = _optional_string(base, "disk_format")

    layers = tuple(
        InspectLayer(item["digest"], item.get("target_dev"))
        for item in _project_mapping_items(
            raw.get("layers", ()),
            fields={"digest": str, "target_dev": str},
            required=frozenset({"digest"}),
        )
    )
    ports = _inspect_ports(raw.get("ports", ()))
    volumes = tuple(
        InspectVolume(
            name=item["name"],
            mount_path=item.get("mount_path"),
            filesystem=item.get("filesystem"),
            read_only=item.get("read_only"),
            target_dev=item.get("target_dev"),
        )
        for item in _project_mapping_items(
            raw.get("volumes", ()),
            fields={
                "name": str,
                "mount_path": str,
                "filesystem": str,
                "read_only": bool,
                "target_dev": str,
            },
            required=frozenset({"name"}),
        )
    )

    guest_ip = _optional_string(raw, "guest_ip")
    raw_ssh = raw.get("ssh")
    if raw_ssh is not None:
        if not isinstance(raw_ssh, Mapping):
            raise StateError("run ledger contains an invalid public SSH endpoint")
        ssh_host = _optional_string(raw_ssh, "host")
        ssh_port = _optional_integer(raw_ssh, "port")
    else:
        ssh_host = _optional_string(raw, "ssh_host")
        ssh_port = _optional_integer(raw, "ssh_local_port")
    if ssh_host is None:
        ssh_host = guest_ip

    return InspectRecord(
        schema_version=1,
        record=snapshot.record,
        lifecycle=lifecycle,
        detail=CloudImageInspectDetail(
            base=InspectBase(base_digest, base_arch, base_format),
            layers=layers,
            memory_mib=_optional_integer(raw, "memory_mib"),
            vcpus=_optional_integer(raw, "vcpus"),
            network=_optional_string(raw, "network"),
            ports=ports,
            volumes=volumes,
            ssh=InspectSshEndpoint(ssh_host, 22 if ssh_port is None else ssh_port),
            guest_ip=guest_ip,
        ),
    )


def _aggregation_error(
    *,
    operation: RuntimeOperation,
    code: str,
    message: str,
    record: ExistingRunRecord | None = None,
    name: str | None = None,
    entry_token: str | None = None,
) -> RunAggregationError:
    return RunAggregationError(
        name=record.name if record is not None else name,
        entry_token=entry_token,
        operation=operation,
        dispatch_key=record.dispatch_key if record is not None else None,
        code=code,
        message=message,
    )


def _sorted_unique_errors(errors: list[RunAggregationError]) -> tuple[RunAggregationError, ...]:
    keyed: dict[tuple[str, str, str], RunAggregationError] = {}
    for error in errors:
        key = (
            error.name or error.entry_token or "",
            error.code,
            error.operation.value,
        )
        keyed.setdefault(key, error)
    return tuple(keyed[key] for key in sorted(keyed))


def _project_or_error(
    snapshot: state.RunLedgerSnapshot,
    *,
    operation: RuntimeOperation,
    stale: bool,
) -> tuple[RunSummary | None, RunAggregationError | None]:
    try:
        return _project_summary(snapshot, stale=stale), None
    except (RecursionError, StateError, TypeError, ValueError):
        return None, _aggregation_error(
            operation=operation,
            record=snapshot.record,
            code="invalid-ledger",
            message="invalid run ledger",
        )


def ps(*, roots: StatePaths | None = None) -> RunAggregationResult:
    """Return deterministic durable summaries without backend calls or writes."""
    resolved_roots = roots or state.resolve_roots()
    snapshots, snapshot_errors = state.enumerate_run_snapshots(resolved_roots)
    summaries: list[RunSummary] = []
    errors = list(snapshot_errors)
    for snapshot in snapshots:
        summary, error = _project_or_error(snapshot, operation=RuntimeOperation.PS, stale=True)
        if summary is not None:
            summaries.append(summary)
        if error is not None:
            errors.append(error)
    return RunAggregationResult(
        tuple(sorted(summaries, key=lambda item: item.name)),
        _sorted_unique_errors(errors),
    )


@dataclass(frozen=True, slots=True)
class _ReadObservationResult:
    aggregation: RunAggregationResult
    snapshots: tuple[state.RunLedgerSnapshot, ...]


@dataclass(slots=True)
class _ReadObservationFlight:
    owner: int
    done: threading.Event = dataclass_field(default_factory=threading.Event)
    result: _ReadObservationResult | None = None
    discovery: RunAggregationResult | None = None
    failed: bool = False


_READ_OBSERVATION_LOCK = threading.Lock()
_READ_OBSERVATION_FLIGHTS: dict[tuple[Any, ...], _ReadObservationFlight] = {}
_NATIVE_READ_KEY = DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ)


def _unobserved_reconciliation(
    roots: StatePaths,
    names: tuple[str, ...],
    code: str,
    discovery: RunAggregationResult | None,
) -> RunAggregationResult:
    """Keep discoverable stale rows without another provider observation."""
    try:
        snapshots, snapshot_errors = state.enumerate_run_snapshots(
            roots, observation_budget=state.RunObservationWaitBudget(0)
        )
    except StateError:
        if discovery is not None:
            return _unobserved_aggregation(discovery, names)
        snapshots, snapshot_errors = (), ()
    return _unobserved_projection(snapshots, snapshot_errors, names, code)


def _unobserved_projection(
    snapshots: tuple[state.RunLedgerSnapshot, ...],
    snapshot_errors: tuple[RunAggregationError, ...],
    names: tuple[str, ...],
    code: str,
) -> RunAggregationResult:
    summaries: list[RunSummary] = []
    errors = [replace(error, operation=RuntimeOperation.RECONCILE) for error in snapshot_errors]
    for snapshot in snapshots:
        summary, error = _project_or_error(snapshot, operation=RuntimeOperation.RECONCILE, stale=True)
        if summary is not None:
            summaries.append(summary)
        if error is not None:
            errors.append(error)
    for name in sorted(set(names) | {snapshot.record.name for snapshot in snapshots}):
        errors.append(
            _aggregation_error(
                operation=RuntimeOperation.RECONCILE,
                name=name,
                code=code,
                message="run observation is unavailable",
            )
        )
    return RunAggregationResult(tuple(sorted(summaries, key=lambda item: item.name)), _sorted_unique_errors(errors))


def _failed_join_reconciliation(
    roots: StatePaths,
    budget: state.RunObservationWaitBudget,
    binding: state._RunObservationBinding,
    code: str,
    observer: Callable[[state.RunLedgerSnapshot], None] | None,
    discovery: RunAggregationResult | None,
) -> RunAggregationResult:
    """Native failure is stale discovery; legacy providers remain independent."""
    try:
        snapshots, errors = state.enumerate_run_snapshots(roots, observation_budget=budget)
    except StateError:
        if discovery is not None:
            return _unobserved_aggregation(discovery, binding.names)
        return _unobserved_projection((), (), binding.names, code)
    legacy = tuple(item for item in snapshots if item.record.dispatch_key != _NATIVE_READ_KEY)
    publish: list[state.RunLedgerSnapshot] = []
    independent = _reconcile_snapshots(roots, budget, legacy, errors, publish.append)
    if observer is not None:
        for snapshot in publish:
            observer(snapshot)
    return _native_stale_with_independent_legacy(independent, snapshots, binding.names, code)


def _native_stale_with_independent_legacy(
    independent: RunAggregationResult,
    snapshots: tuple[state.RunLedgerSnapshot, ...],
    names: tuple[str, ...],
    code: str,
) -> RunAggregationResult:
    legacy_names = {item.record.name for item in snapshots if item.record.dispatch_key != _NATIVE_READ_KEY}
    native = tuple(item for item in snapshots if item.record.dispatch_key == _NATIVE_READ_KEY)
    stale = _unobserved_projection(native, (), tuple(name for name in names if name not in legacy_names), code)
    return RunAggregationResult(
        tuple(sorted(independent.summaries + stale.summaries, key=lambda item: item.name)),
        _sorted_unique_errors(list(independent.errors + stale.errors)),
    )


def _require_current_shared_snapshot(
    current: state.RunLedgerSnapshot,
    observed: state.RunLedgerSnapshot,
) -> None:
    if current.record != observed.record:
        raise StateError("run identity changed after shared observation")
    if current.state == observed.state:
        return
    if current.state.get("status") == "removed":
        raise StateError("run was removed after shared observation")
    observation_fields = {"status", "lifecycle_revision", "vz_status", "vz_logs"}
    current_stable = {key: value for key, value in current.state.items() if key not in observation_fields}
    observed_stable = {key: value for key, value in observed.state.items() if key not in observation_fields}
    if current_stable != observed_stable:
        raise StateError("run authority changed after shared observation")
    raise RuntimeBusyError("shared run observation was superseded")


def _unobserved_aggregation(
    aggregation: RunAggregationResult,
    names: tuple[str, ...],
) -> RunAggregationResult:
    errors = list(aggregation.errors)
    for name in sorted(set(names) | {item.record.name for item in aggregation.summaries}):
        errors.append(
            _aggregation_error(
                operation=RuntimeOperation.RECONCILE,
                name=name,
                code="runtime-failure",
                message="shared run observation is unavailable",
            )
        )
    return RunAggregationResult(
        tuple(replace(summary, stale=True) for summary in aggregation.summaries),
        _sorted_unique_errors(errors),
    )


def _validate_shared_native_snapshot(
    roots: StatePaths,
    snapshot: state.RunLedgerSnapshot,
    budget: state.RunObservationWaitBudget,
    binding: state._RunObservationBinding,
) -> None:
    adapter = _native_vz_adapter()
    # Configuration/tool identities and custody are freshly checked, not
    # capability reports or provider observations borrowed from the leader.
    config = None
    if snapshot.state["status"] != "removed":
        config = adapter.host_config_for_run(
            roots, snapshot.record.name, expected_record=snapshot.record, _observation_budget=budget
        )
    with state.locked_existing_run(
        roots,
        snapshot.record.name,
        expected=snapshot.record,
        observation_budget=budget,
    ) as authority:
        _require_current_shared_snapshot(authority.snapshot, snapshot)
        binding.verify()
        if config is not None:
            with adapter._custody(
                config, lock_timeout=state.RUN_OBSERVATION_TIMEOUT_SECONDS, observation_budget=budget
            ):
                authority.verify_binding()
                binding.verify()
        else:
            authority.verify_binding()


def _joined_observation(
    roots: StatePaths,
    budget: state.RunObservationWaitBudget,
    binding: state._RunObservationBinding,
    shared: _ReadObservationResult,
    observer: Callable[[state.RunLedgerSnapshot], None] | None,
) -> RunAggregationResult:
    try:
        binding.verify()
    except StateError:
        return _failed_join_reconciliation(roots, budget, binding, "runtime-failure", observer, shared.aggregation)
    try:
        snapshots, errors = state.enumerate_run_snapshots(roots, observation_budget=budget)
    except StateError:
        return _unobserved_aggregation(shared.aggregation, binding.names)
    # Only native read observations are shared. Legacy/KVM adapters retain
    # independent reconciliation, including their existing failure behavior.
    native_names = {
        item.record.name for item in shared.aggregation.summaries if item.record.dispatch_key == _NATIVE_READ_KEY
    } | {
        error.name
        for error in shared.aggregation.errors
        if error.dispatch_key == _NATIVE_READ_KEY and error.name is not None
    }
    legacy = tuple(
        item
        for item in snapshots
        if item.record.dispatch_key != _NATIVE_READ_KEY and item.record.name not in native_names
    )
    legacy_publish: list[state.RunLedgerSnapshot] = []
    publish: list[state.RunLedgerSnapshot] = []
    result = _reconcile_snapshots(roots, budget, legacy, errors, legacy_publish.append)
    summaries = list(result.summaries)
    combined_errors = list(result.errors)
    busy_names = {error.name for error in errors if error.code == "runtime-busy"}
    fresh = {item.record.name: item for item in shared.snapshots if item.record.dispatch_key == _NATIVE_READ_KEY}
    for snapshot in snapshots:
        if snapshot.record.dispatch_key != _NATIVE_READ_KEY and snapshot.record.name not in native_names:
            continue
        name = snapshot.record.name
        observed = fresh.get(name)
        stale = True
        failure = None
        if name not in busy_names and observed is not None:
            try:
                _require_current_shared_snapshot(snapshot, observed)
                _validate_shared_native_snapshot(roots, observed, budget, binding)
                stale = False
            except RuntimeBusyError:
                failure = "runtime-busy"
            except (OSError, StateError, TypeError, ValueError):
                failure = "invalid-ledger"
            except Exception:
                failure = "runtime-failure"
        summary, error = _project_or_error(snapshot, operation=RuntimeOperation.RECONCILE, stale=stale)
        if summary is not None:
            summaries.append(summary)
        if error is not None:
            combined_errors.append(error)
        if failure is not None:
            combined_errors.append(
                _aggregation_error(
                    operation=RuntimeOperation.RECONCILE,
                    record=snapshot.record,
                    code=failure,
                    message="shared run observation is no longer current",
                )
            )
        elif observed is None or not stale:
            combined_errors.extend(error for error in shared.aggregation.errors if error.name == name)
        if not stale:
            publish.append(observed)
    try:
        binding.verify()
    except StateError:
        if observer is not None:
            for snapshot in legacy_publish:
                observer(snapshot)
        return _native_stale_with_independent_legacy(result, snapshots, binding.names, "runtime-failure")
    if observer is not None:
        for snapshot in legacy_publish + publish:
            observer(snapshot)
    return RunAggregationResult(
        tuple(sorted(summaries, key=lambda item: item.name)), _sorted_unique_errors(combined_errors)
    )


def reconcile(
    *,
    _observation_budget: state.RunObservationWaitBudget | None = None,
    roots: StatePaths | None = None,
    _snapshot_observer: Callable[[state.RunLedgerSnapshot], None] | None = None,
) -> RunAggregationResult:
    """Share only an ongoing selected-root read, never a completed observation."""
    resolved_roots = roots or state.resolve_roots()
    budget = _observation_budget if _observation_budget is not None else state.RunObservationWaitBudget()
    with state._pinned_run_observation_binding(resolved_roots) as binding:
        if binding is None or not binding.names:
            return _reconcile_producer(resolved_roots, budget, _snapshot_observer)
        key = binding.key
        flight: _ReadObservationFlight | None = None
        leader = False
        snapshots: list[state.RunLedgerSnapshot] = []
        try:
            with _READ_OBSERVATION_LOCK:
                flight = _READ_OBSERVATION_FLIGHTS.get(key)
                leader = flight is None
                if leader:
                    flight = _ReadObservationFlight(threading.get_ident())
                    _READ_OBSERVATION_FLIGHTS[key] = flight
            assert flight is not None
            if not leader:
                if flight.owner == threading.get_ident():
                    return _unobserved_reconciliation(resolved_roots, binding.names, "runtime-busy", flight.discovery)
                started = time.monotonic()
                try:
                    completed = flight.done.wait(budget.remaining_seconds)
                finally:
                    budget.charge_wait(started)
                if not completed:
                    return _failed_join_reconciliation(
                        resolved_roots, budget, binding, "runtime-busy", _snapshot_observer, flight.discovery
                    )
                if flight.failed:
                    return _failed_join_reconciliation(
                        resolved_roots, budget, binding, "runtime-failure", _snapshot_observer, flight.discovery
                    )
                assert flight.result is not None
                return _joined_observation(resolved_roots, budget, binding, flight.result, _snapshot_observer)
            aggregation = _produce_read_observation(resolved_roots, budget, flight, snapshots.append)
            binding.verify_roots()
            flight.result = _ReadObservationResult(aggregation, tuple(snapshots))
        except BaseException:
            if leader and flight is not None:
                flight.failed = True
            raise
        finally:
            if leader and flight is not None:
                with _READ_OBSERVATION_LOCK:
                    if _READ_OBSERVATION_FLIGHTS.get(key) is flight:
                        del _READ_OBSERVATION_FLIGHTS[key]
                flight.done.set()
        # No coordinator/run/custody lock or live entry surrounds user callbacks.
        # A reentrant observer therefore starts a new independent observation.
        if _snapshot_observer is not None:
            for snapshot in snapshots:
                _snapshot_observer(snapshot)
        return aggregation


def _produce_read_observation(
    roots: StatePaths,
    budget: state.RunObservationWaitBudget,
    flight: _ReadObservationFlight,
    observer: Callable[[state.RunLedgerSnapshot], None],
) -> RunAggregationResult:
    snapshots, errors = state.enumerate_run_snapshots(roots, observation_budget=budget)
    # Only stale discovery can survive a failed join/read. This comes from the
    # producer's existing enumeration, never an extra metadata/provider read.
    flight.discovery = _unobserved_projection(snapshots, errors, (), "runtime-busy")
    aggregation = _reconcile_snapshots(roots, budget, snapshots, errors, observer)
    flight.discovery = aggregation
    return aggregation


def _reconcile_producer(
    roots: StatePaths,
    budget: state.RunObservationWaitBudget,
    observer: Callable[[state.RunLedgerSnapshot], None] | None,
) -> RunAggregationResult:
    snapshots, snapshot_errors = state.enumerate_run_snapshots(roots, observation_budget=budget)
    return _reconcile_snapshots(roots, budget, snapshots, snapshot_errors, observer)


def _reconcile_snapshots(
    resolved_roots: StatePaths,
    _observation_budget: state.RunObservationWaitBudget,
    snapshots: tuple[state.RunLedgerSnapshot, ...],
    snapshot_errors: tuple[RunAggregationError, ...],
    _snapshot_observer: Callable[[state.RunLedgerSnapshot], None] | None,
) -> RunAggregationResult:
    summaries: list[RunSummary] = []
    errors = [
        RunAggregationError(
            name=error.name,
            entry_token=error.entry_token,
            operation=RuntimeOperation.RECONCILE,
            dispatch_key=error.dispatch_key,
            code=error.code,
            message=error.message,
        )
        for error in snapshot_errors
    ]
    busy_names = {error.name for error in snapshot_errors if error.code == "runtime-busy"}
    for snapshot in snapshots:
        record = snapshot.record
        try:
            if record.name in busy_names:
                summary, projection_error = _project_or_error(
                    snapshot, operation=RuntimeOperation.RECONCILE, stale=True
                )
                if summary is not None:
                    summaries.append(summary)
                if projection_error is not None:
                    errors.append(projection_error)
                continue
            native = record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ)
            if native and snapshot.state.get("status") == "removed":
                # This is durable history, not a fresh provider-absence claim.
                # Removed history must not compete for live provider custody.
                summary = _project_summary(snapshot, stale=False)
                if _snapshot_observer is not None:
                    _snapshot_observer(snapshot)
                summaries.append(summary)
                continue
            if native:
                adapter = _preflight_existing_adapter(
                    record,
                    RuntimeOperation.RECONCILE,
                    resolved_roots,
                    _observation_budget=_observation_budget,
                )
            else:
                adapter = _preflight_existing_adapter(record, RuntimeOperation.RECONCILE, resolved_roots)
            if adapter is cloud_runtime:
                adapter_result = cloud_runtime.reconcile_run(
                    record.name,
                    roots=resolved_roots,
                    _expected_record=record,
                )
            elif native:
                adapter_result = adapter.refresh_run(
                    resolved_roots,
                    record.name,
                    expected_record=record,
                    _observation_budget=_observation_budget,
                )
            else:
                adapter_result = lima.reconcile_run(
                    record.name,
                    roots=resolved_roots,
                    _expected_record=record,
                )
            if record.dispatch_key == DispatchKey(RuntimeKind.OCI_ROOT, RuntimeBackend.LIMA_VZ):
                # refresh_run returns the state written through its locked authority.
                # A second unlocked ledger read can collide with the next poll's
                # atomic status write despite unchanged ownership and provider state.
                projected = state.snapshot_from_runtime_observation(record, adapter_result)
            else:
                refreshed = state.read_run_ledger_snapshot(resolved_roots, record.name)
                if refreshed.record != record:
                    raise StateError("run ledger changed during reconciliation")
                projected = refreshed
                if record.state_schema_version == 1:
                    observed_state = adapter_result.get("state") if isinstance(adapter_result, Mapping) else None
                    if not isinstance(observed_state, Mapping):
                        raise StateError("runtime reconciliation returned no observed state")
                    projected = state.snapshot_from_runtime_observation(record, observed_state)
            summary, error = _project_or_error(
                projected,
                operation=RuntimeOperation.RECONCILE,
                stale=False,
            )
            if summary is None or error is not None:
                raise StateError("invalid reconciled run ledger")
            if _snapshot_observer is not None:
                _snapshot_observer(projected)
            summaries.append(summary)
            adapter_warnings = adapter_result.get("warnings") if isinstance(adapter_result, Mapping) else None
            if isinstance(adapter_warnings, (list, tuple)) and adapter_warnings:
                errors.append(
                    _aggregation_error(
                        operation=RuntimeOperation.RECONCILE,
                        record=record,
                        code="runtime-warning",
                        message="runtime status changed during reconciliation",
                    )
                )
        except RuntimeBusyError:
            summary, projection_error = _project_or_error(snapshot, operation=RuntimeOperation.RECONCILE, stale=True)
            if summary is not None:
                summaries.append(summary)
            if projection_error is not None:
                errors.append(projection_error)
            errors.append(
                _aggregation_error(
                    operation=RuntimeOperation.RECONCILE,
                    record=record,
                    code="runtime-busy",
                    message="run observation is busy",
                )
            )
        except (RuntimeCapabilityError, RuntimePreflightError):
            summary, projection_error = _project_or_error(
                snapshot,
                operation=RuntimeOperation.RECONCILE,
                stale=True,
            )
            if summary is not None:
                summaries.append(summary)
            if projection_error is not None:
                errors.append(projection_error)
            errors.append(
                _aggregation_error(
                    operation=RuntimeOperation.RECONCILE,
                    record=record,
                    code="runtime-capability",
                    message="runtime reconciliation is unavailable",
                )
            )
        except Exception:
            summary, projection_error = _project_or_error(
                snapshot,
                operation=RuntimeOperation.RECONCILE,
                stale=True,
            )
            if summary is not None:
                summaries.append(summary)
            if projection_error is not None:
                errors.append(projection_error)
            errors.append(
                _aggregation_error(
                    operation=RuntimeOperation.RECONCILE,
                    record=record,
                    code="runtime-failure",
                    message="runtime reconciliation failed",
                )
            )
    return RunAggregationResult(
        tuple(sorted(summaries, key=lambda item: item.name)),
        _sorted_unique_errors(errors),
    )


__all__ = (
    "bind_run_request_volumes",
    "commit",
    "exec",
    "inspect_run",
    "logs",
    "preflight_existing_record",
    "preflight_run_capabilities",
    "preflight_run_request",
    "ps",
    "reconcile",
    "require_existing_preflight",
    "require_run_preflight",
    "resolve_existing_run",
    "resolve_run_request",
    "rm",
    "run",
    "shell",
    "start",
    "stop",
)
