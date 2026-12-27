"""Parent-side hard wall-clock supervisor for one OCI layer materialization."""

from __future__ import annotations

import errno
import hashlib
import math
import os
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .digest import normalize_digest
from .errors import ArtifactValidationError, UnsupportedPlatformError
from .oci_converter import DEFAULT_LAYER_CONVERSION_LIMITS, LAYER_INTAKE_POLICY_ID
from .oci_packer import (
    SQUASHFS_PACK_POLICY_ID,
    SquashFSPackProfile,
    VerifiedSquashFSToolchain,
    process_resource_detail,
    process_resource_failure,
)
from .oci_process import OCIProcessSpec
from .oci_provenance import Descriptor, canonical_json_bytes
from .oci_rejection import Diagnostic
from .oci_source import SnapshottedOCIArchive, SnapshottedOCIImage
from .oci_store import DerivedLayerOccurrence, DerivedSquashFSKey, MaterializationResult, OCIStore, parent_chain_digest
from .oci_worker_limits import OCI_WORKER_NPROC_LIMIT
from .oci_worker_protocol import (
    MAX_OCI_WORKER_MESSAGE_BYTES,
    OCI_WORKER_FAILURE_ERRNOS,
    OCI_WORKER_FAILURE_STAGES,
    OCIWorkerProtocolError,
    OCIWorkerRequest,
    OCIWorkerResponse,
    validate_worker_failure_code,
    validate_worker_io_errno,
    validate_worker_operation_stage,
)
from .state import StatePaths
from .web_job_client import (
    PreparationToolHold,
    defer_preparation_termination,
    defer_web_cancellation,
    preparation_custody_held,
    require_preparation_custody_owner,
    retain_preparation_custody,
)

_WORKER_MODULE = "palimpsest_local.oci_materializer_worker"
_SCRATCH_PREFIX = ".oci-materializer-worker-"
_WORKER_RESOURCE_STAGE_DETAILS = {
    "limits": "worker resource-limit setup",
    "packing": "SquashFS packing",
    "packer-dependency-inspection": "packer dependency inspection",
    "packer-final-spawn": "final filesystem-packer spawn",
    "packer-pinned-version": "pinned filesystem-packer version spawn",
    "packer-toolchain-version": "toolchain version check",
    "source": "source access",
    "staging": "layer staging",
    "store": "derived-store operation",
}
_WORKER_RESOURCE_ERRNO_DETAILS = {
    errno.EAGAIN: "EAGAIN",
    errno.ENOMEM: "ENOMEM",
}


class OCIHardWorkerError(ArtifactValidationError):
    """Stable path-free failure from the parent worker boundary."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        failure_code: str | None = None,
        failure_stage: str | None = None,
        failure_errno: int | None = None,
        io_errno: int | None = None,
        operation_stage: str | None = None,
        returncode: int | None = None,
    ):
        validate_worker_failure_code(code.removeprefix("oci-worker-"), failure_code)
        validate_worker_io_errno(failure_code, io_errno)
        validate_worker_operation_stage(operation_stage)
        if failure_stage is not None and (
            type(failure_stage) is not str
            or failure_stage not in OCI_WORKER_FAILURE_STAGES
            or code != "oci-worker-resource"
        ):
            raise OCIWorkerProtocolError("OCI worker failure stage is invalid")
        if failure_errno is not None and (
            type(failure_errno) is not int or failure_errno not in OCI_WORKER_FAILURE_ERRNOS or failure_stage is None
        ):
            raise OCIWorkerProtocolError("OCI worker failure errno is invalid")
        self.code = code
        self.operation_stage = operation_stage
        self.failure_code = failure_code
        self.failure_stage = failure_stage
        self.failure_errno = failure_errno
        self.io_errno = io_errno
        self.diagnostic = Diagnostic(
            code.removeprefix("oci-worker-").removeprefix("oci-"),
            failure_code,
            operation_stage,
            failure_stage,
            failure_errno,
            io_errno,
            returncode,
        )
        super().__init__(f"{code}: {detail}; {self.diagnostic.text()}")

    @classmethod
    def terminated(cls, returncode: int, detail: str) -> OCIHardWorkerError:
        category = "signal" if returncode < 0 else "exit"
        return cls(f"oci-worker-{category}", detail, returncode=returncode)


class _WorkerBoundaryFailure(OCIHardWorkerError):
    """Internal failure that preserves ownership of a possibly live worker."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        process: subprocess.Popen[bytes],
        reaped: bool,
    ):
        self.process = process
        self.reaped = reaped
        super().__init__(code, detail, returncode=process.returncode if reaped else None)


def _reported_worker_resource_detail(response: OCIWorkerResponse) -> str:
    """Render only parent-owned fixed text after an independent allowlist check."""
    stage = response.failure_stage
    failure_errno = response.failure_errno
    if stage is None and failure_errno is None:
        return (
            "materializer worker reported a resource failure; check process/thread, memory, and "
            f"service/cgroup limits; worker RLIMIT_NPROC remains capped at {OCI_WORKER_NPROC_LIMIT}; "
            "the exact limiting resource is not identified"
        )
    if not isinstance(stage, str) or stage not in _WORKER_RESOURCE_STAGE_DETAILS:
        raise OCIHardWorkerError("oci-worker-protocol", "materializer worker failure stage is invalid")
    if failure_errno is not None and (
        type(failure_errno) is not int or failure_errno not in _WORKER_RESOURCE_ERRNO_DETAILS
    ):
        raise OCIHardWorkerError("oci-worker-protocol", "materializer worker failure errno is invalid")
    errno_detail = (
        f"; operating-system errno {_WORKER_RESOURCE_ERRNO_DETAILS[failure_errno]}"
        if failure_errno is not None
        else "; no operating-system errno was reported"
    )
    return (
        f"materializer worker reported a resource failure during {_WORKER_RESOURCE_STAGE_DETAILS[stage]}"
        f"{errno_detail}; check process/thread, memory, and service/cgroup limits; "
        f"worker RLIMIT_NPROC remains capped at {OCI_WORKER_NPROC_LIMIT}; "
        "no automatic retry or limit change was attempted"
    )


def _validate_worker_response_binding(response: OCIWorkerResponse, request: OCIWorkerRequest) -> None:
    if response.nonce != request.nonce or response.request_digest != request.digest:
        raise OCIHardWorkerError("oci-worker-protocol", "materializer worker response binding is invalid")


@dataclass(frozen=True, slots=True)
class OCIImageMaterializationReceipt:
    """Path-free, ordered result for one fully materialized OCI image graph."""

    source_snapshot_binding_digest: str
    source_image_digest: str
    root_descriptor: Descriptor
    manifest_digest: str
    config_descriptor: Descriptor
    platform_os: str
    platform_architecture: str
    layer_descriptors: tuple[Descriptor, ...]
    layer_diff_ids: tuple[str, ...]
    process: OCIProcessSpec
    results: tuple[MaterializationResult, ...]

    def __post_init__(self) -> None:
        for field_name in (
            "source_snapshot_binding_digest",
            "source_image_digest",
            "manifest_digest",
        ):
            value = getattr(self, field_name)
            try:
                normalized = normalize_digest(value)
            except (ArtifactValidationError, TypeError, ValueError):
                raise OCIHardWorkerError("oci-image-receipt", "image materialization digest is invalid") from None
            if normalized != value:
                raise OCIHardWorkerError("oci-image-receipt", "image materialization digest is not canonical")
        if not isinstance(self.root_descriptor, Descriptor) or not isinstance(self.config_descriptor, Descriptor):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization metadata is invalid")
        if not isinstance(self.process, OCIProcessSpec):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization process is invalid")
        if self.platform_os != "linux" or self.platform_architecture not in ("amd64", "arm64"):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization platform is unsupported")
        if (
            not isinstance(self.layer_descriptors, tuple)
            or any(not isinstance(descriptor, Descriptor) for descriptor in self.layer_descriptors)
            or not isinstance(self.layer_diff_ids, tuple)
            or len(self.layer_descriptors) != len(self.layer_diff_ids)
        ):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization layer sources are invalid")
        for diff_id in self.layer_diff_ids:
            try:
                normalized = normalize_digest(diff_id)
            except (ArtifactValidationError, TypeError, ValueError):
                raise OCIHardWorkerError("oci-image-receipt", "image materialization DiffID is invalid") from None
            if normalized != diff_id:
                raise OCIHardWorkerError("oci-image-receipt", "image materialization DiffID is not canonical")
        if not isinstance(self.results, tuple) or not self.results:
            raise OCIHardWorkerError("oci-image-receipt", "image materialization results are invalid")
        if any(not isinstance(result, MaterializationResult) for result in self.results):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization results are invalid")
        if tuple(result.receipt.ordinal for result in self.results) != tuple(range(len(self.results))):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization order is invalid")
        if len(self.results) != len(self.layer_descriptors):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization layer count is inconsistent")
        if len({result.receipt.store_id for result in self.results}) != 1:
            raise OCIHardWorkerError("oci-image-receipt", "image materialization store binding is inconsistent")
        if any(
            result.receipt.source_snapshot_binding_digest != self.source_snapshot_binding_digest
            or result.receipt.source_image_digest != self.source_image_digest
            for result in self.results
        ):
            raise OCIHardWorkerError("oci-image-receipt", "image materialization source binding is inconsistent")

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_descriptor": self.config_descriptor.to_dict(),
            "layers": [
                {"compressed": descriptor.to_dict(), "diff_id": diff_id, "ordinal": ordinal}
                for ordinal, (descriptor, diff_id) in enumerate(
                    zip(self.layer_descriptors, self.layer_diff_ids, strict=True)
                )
            ],
            "manifest_digest": self.manifest_digest,
            "platform": {"architecture": self.platform_architecture, "os": self.platform_os},
            "process": self.process.to_dict(),
            "retention": "none",
            "results": [result.to_dict() for result in self.results],
            "root_descriptor": self.root_descriptor.to_dict(),
            "schema": "palimpsest.oci-image-materialization.v2",
            "source_image_digest": self.source_image_digest,
            "source_snapshot_binding_digest": self.source_snapshot_binding_digest,
        }

    @property
    def digest(self) -> str:
        return f"sha256:{hashlib.sha256(canonical_json_bytes(self.to_dict())).hexdigest()}"


def _fixed_env(scratch: Path) -> dict[str, str]:
    return {
        "LANG": "C",
        "LC_ALL": "C",
        "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
        "PYTHONHASHSEED": "0",
        "TZ": "UTC",
        # tempfile otherwise chooses global /tmp on the worker boot disk even
        # though cwd is the pinned service scratch. Large ML layers must keep
        # both anonymous tar spools on the explicitly selected data filesystem.
        "TMPDIR": os.fspath(scratch),
    }


def _signal_group(process: subprocess.Popen[bytes], selected_signal: signal.Signals) -> None:
    try:
        os.killpg(process.pid, selected_signal)
    except (OSError, ProcessLookupError):
        pass


def _wait_bounded(process: subprocess.Popen[bytes], timeout_seconds: float) -> bool:
    try:
        process.wait(timeout=timeout_seconds)
        return True
    except subprocess.TimeoutExpired:
        return False


def _group_exists(process_group: int) -> bool:
    try:
        os.killpg(process_group, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_group_gone(process_group: int, timeout_seconds: float) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while _group_exists(process_group):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.01, remaining))
    return True


def _terminate_worker(process: subprocess.Popen[bytes], grace_seconds: float, *, no_force: bool = False) -> bool:
    _signal_group(process, signal.SIGTERM)
    leader_reaped = _wait_bounded(process, grace_seconds)
    group_gone = _wait_group_gone(process.pid, grace_seconds)
    if no_force:
        return leader_reaped and group_gone
    if not group_gone:
        _signal_group(process, signal.SIGKILL)
    if not leader_reaped:
        leader_reaped = _wait_bounded(process, grace_seconds)
    if not group_gone:
        group_gone = _wait_group_gone(process.pid, grace_seconds)
    return leader_reaped and group_gone


def _cleanup_scratch(scratch: Path, scratch_fd: int, expected_parent: Path, *, no_force: bool = False) -> None:
    cleaned = False
    try:
        opened = os.fstat(scratch_fd)
        visible = os.stat(scratch, follow_symlinks=False)
        if (
            scratch.parent != expected_parent
            or not scratch.name.startswith(_SCRATCH_PREFIX)
            or not stat.S_ISDIR(opened.st_mode)
            or not stat.S_ISDIR(visible.st_mode)
            or (opened.st_dev, opened.st_ino) != (visible.st_dev, visible.st_ino)
            or opened.st_uid != os.geteuid()
            or stat.S_IMODE(opened.st_mode) != 0o700
        ):
            if no_force:
                raise PreparationToolHold("materializer scratch identity is unknown; custody retained")
            return
        shutil.rmtree(scratch)
        cleaned = True
    except OSError:
        if no_force:
            raise PreparationToolHold("materializer scratch cleanup failed; custody retained") from None
        return
    finally:
        if no_force and not cleaned:
            retain_preparation_custody(scratch, scratch_fd)
        else:
            try:
                os.close(scratch_fd)
            except OSError:
                if no_force:
                    retain_preparation_custody(scratch, scratch_fd)
                    raise PreparationToolHold("materializer scratch descriptor cleanup is unknown") from None


def _background_reap(
    process: subprocess.Popen[bytes],
    scratch: Path,
    scratch_fd: int,
    expected_parent: Path,
) -> None:
    def reap() -> None:
        reaped = False
        try:
            process.wait()
            while _group_exists(process.pid):
                _signal_group(process, signal.SIGKILL)
                time.sleep(0.05)
            reaped = True
        finally:
            if reaped:
                _cleanup_scratch(scratch, scratch_fd, expected_parent)
            else:
                os.close(scratch_fd)

    try:
        thread = threading.Thread(target=reap, name="palimpsest-oci-worker-reaper", daemon=True)
    except BaseException:
        os.close(scratch_fd)
        raise
    try:
        thread.start()
    except BaseException as exc:
        # As with the I/O helpers, start() can fail after creating a thread.
        # Only proven native creation failure leaves this pin caller-owned;
        # an actual or pending reaper must remain its exclusive closer.
        if thread.ident is None and isinstance(exc, RuntimeError) and str(exc) == "can't start new thread":
            os.close(scratch_fd)
        raise


def _spawn_and_exchange(
    request: OCIWorkerRequest,
    *,
    scratch: Path,
    timeout_seconds: float,
    grace_seconds: float,
    command: tuple[str, ...] | None = None,
    register_worker: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> tuple[bytes, int, subprocess.Popen[bytes]]:
    if request.no_force:
        require_preparation_custody_owner()
    deadline = time.monotonic() + timeout_seconds
    request_bytes = request.to_json_bytes()
    output = bytearray()
    output_overflow = threading.Event()
    threads: tuple[threading.Thread, ...] = ()
    start_attempts = 0
    selected_command = command or (sys.executable, "-I", "-m", _WORKER_MODULE)
    if request.no_force and command is None:
        package_root = os.fspath(Path(__file__).resolve().parent)
        cache_prefix = f"/nonexistent-palimpsest-vz-{uuid.uuid4().hex}"
        if os.path.lexists(cache_prefix):
            raise OCIHardWorkerError("oci-worker-input", "isolated worker cache prefix already exists")
        selected_command = (
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-X",
            f"pycache_prefix={cache_prefix}",
            "-c",
            (
                "import importlib.util,runpy,sys\n"
                "root = sys.argv[1]\n"
                "spec = importlib.util.spec_from_file_location("
                "'palimpsest_local', root + '/__init__.py', submodule_search_locations=[root])\n"
                "if spec is None or spec.loader is None:\n"
                "    raise RuntimeError('selected materializer package cannot be loaded')\n"
                "package = importlib.util.module_from_spec(spec)\n"
                "sys.modules['palimpsest_local'] = package\n"
                "spec.loader.exec_module(package)\n"
                "runpy.run_module(sys.argv[2], run_name='__main__')\n"
            ),
            package_root,
            _WORKER_MODULE,
        )
    process = None

    def write_request() -> None:
        assert process.stdin is not None
        try:
            process.stdin.write(request_bytes)
        except (BrokenPipeError, OSError):
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    def read_response() -> None:
        assert process.stdout is not None
        try:
            while True:
                remaining = MAX_OCI_WORKER_MESSAGE_BYTES + 1 - len(output)
                if remaining <= 0:
                    output_overflow.set()
                    process.stdout.close()
                    return
                chunk = process.stdout.read(min(64 * 1024, remaining))
                if not chunk:
                    return
                output.extend(chunk)
        except OSError:
            return
        finally:
            try:
                process.stdout.close()
            except OSError:
                pass

    try:
        with defer_web_cancellation(), defer_preparation_termination():
            try:
                process = subprocess.Popen(
                    selected_command,
                    cwd=scratch,
                    env=_fixed_env(scratch),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    start_new_session=True,
                )
                if register_worker is not None:
                    register_worker(process)
            except (OSError, MemoryError) as exc:
                if process_resource_failure(exc):
                    raise OCIHardWorkerError("oci-worker-resource", process_resource_detail(exc)) from None
                raise OCIHardWorkerError("oci-worker-spawn", "materializer worker could not be started") from None
        writer = threading.Thread(target=write_request, name="palimpsest-oci-worker-stdin", daemon=True)
        reader = threading.Thread(target=read_response, name="palimpsest-oci-worker-stdout", daemon=True)
        threads = (writer, reader)
        for thread in threads:
            with defer_web_cancellation(), defer_preparation_termination():
                start_attempts += 1
                thread.start()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(selected_command, timeout_seconds)
        process.wait(timeout=remaining)
        if _group_exists(process.pid):
            if process.returncode:
                raise OCIHardWorkerError.terminated(process.returncode, "materializer worker left a live descendant")
            raise OCIHardWorkerError("oci-worker-protocol", "materializer worker left a live descendant")
        writer.join(timeout=grace_seconds)
        reader.join(timeout=grace_seconds)
        if output_overflow.is_set() or len(output) > MAX_OCI_WORKER_MESSAGE_BYTES:
            raise OCIHardWorkerError("oci-worker-protocol", "materializer worker response exceeds its bound")
        return bytes(output), process.returncode, process
    except BaseException as primary:
        if process is None:
            raise
        reaped = False
        cleanup_failed = False
        try:
            reaped = _terminate_worker(process, grace_seconds, no_force=request.no_force)
            if reaped:
                for index, stream in enumerate((process.stdin, process.stdout)):
                    if index < start_attempts:
                        # start() can be interrupted after creating a thread.
                        # Its owner closes the stream; never contend on that
                        # buffered lock if actual startup cannot be established.
                        if threads[index].ident is not None:
                            threads[index].join(timeout=grace_seconds)
                        elif (
                            index == start_attempts - 1
                            and isinstance(primary, RuntimeError)
                            and str(primary) == "can't start new thread"
                        ):
                            # CPython emits this exact error when native thread
                            # creation fails, before the thread owns its pipe.
                            # An asynchronous interruption is not this contract.
                            if stream is not None:
                                stream.close()
                    elif stream is not None:
                        stream.close()
        except BaseException:
            cleanup_failed = True
        resource_failure = process_resource_failure(primary) or (
            isinstance(primary, RuntimeError) and str(primary) == "can't start new thread"
        )
        timed_out = isinstance(primary, subprocess.TimeoutExpired)
        if resource_failure or timed_out or not reaped or cleanup_failed:
            failure = _WorkerBoundaryFailure(
                "oci-worker-resource"
                if resource_failure
                else "oci-worker-timeout"
                if timed_out
                else "oci-worker-interrupted",
                (
                    "materializer worker exceeded its wall-clock deadline; "
                    if timed_out
                    else "materializer helper failed; check process/thread and memory limits; "
                )
                + ("worker was reaped" if reaped else "worker cleanup is deferred"),
                process=process,
                reaped=reaped,
            )
            if cleanup_failed:
                failure.add_note("helper startup cleanup raised; original worker ownership is retained")
            raise failure from primary
        raise


def materialize_layer_hard(
    image: SnapshottedOCIImage | SnapshottedOCIArchive,
    ordinal: int,
    *,
    source_cas_root: Path,
    roots: StatePaths,
    store: OCIStore,
    packer_path: Path,
    toolchain: VerifiedSquashFSToolchain,
    timeout_seconds: float = 300.0,
    terminate_grace_seconds: float = 1.0,
    pack_profile: SquashFSPackProfile = SquashFSPackProfile.CANONICAL,
    no_force: bool = False,
) -> MaterializationResult:
    """Materialize one validated filesystem occurrence, without granting boot authority."""
    if type(no_force) is not bool:
        raise OCIHardWorkerError("oci-worker-input", "termination policy is invalid")
    if no_force:
        require_preparation_custody_owner()
    if no_force and preparation_custody_held():
        raise PreparationToolHold("previous materializer preparation retains custody")
    if os.name != "posix" or not sys.platform.startswith("linux"):
        raise UnsupportedPlatformError("hard OCI materialization workers require Linux")
    if not isinstance(image, (SnapshottedOCIImage, SnapshottedOCIArchive)) or type(ordinal) is not int:
        raise OCIHardWorkerError("oci-worker-input", "materializer image or ordinal is invalid")
    if not isinstance(roots, StatePaths) or not isinstance(store, OCIStore):
        raise OCIHardWorkerError("oci-worker-input", "materializer store authority is invalid")
    if not isinstance(toolchain, VerifiedSquashFSToolchain):
        raise OCIHardWorkerError("oci-worker-input", "materializer toolchain is invalid")
    if not isinstance(pack_profile, SquashFSPackProfile):
        raise OCIHardWorkerError("oci-worker-input", "materializer pack profile is invalid")
    policy = pack_profile.policy
    for value in (timeout_seconds, terminate_grace_seconds):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < float(value) < float("inf"):
            raise OCIHardWorkerError("oci-worker-input", "materializer deadline is invalid")
    started = time.monotonic()
    occurrence = DerivedLayerOccurrence.from_image(image, ordinal)
    key = DerivedSquashFSKey.for_occurrence(
        occurrence,
        parent_chain_digest=parent_chain_digest(image, ordinal),
        intake_policy_id=LAYER_INTAKE_POLICY_ID,
        intake_policy_fingerprint=DEFAULT_LAYER_CONVERSION_LIMITS.fingerprint,
        pack_policy_id=SQUASHFS_PACK_POLICY_ID,
        pack_policy_fingerprint=policy.fingerprint,
        toolchain=toolchain,
    )

    scratch_parent = roots.runtime_packs
    scratch: Path | None = None
    scratch_fd: int | None = None
    process: subprocess.Popen[bytes] | None = None
    deferred_cleanup = False
    worker_reaped = False
    failure = None
    worker_cleanup_verified = False

    def register_worker(worker):
        nonlocal process
        process = worker

    try:
        with defer_web_cancellation(), defer_preparation_termination():
            try:
                scratch = Path(tempfile.mkdtemp(prefix=_SCRATCH_PREFIX, dir=scratch_parent))
                os.chmod(scratch, 0o700)
                scratch_fd = os.open(scratch, os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW)
            except OSError:
                raise OCIHardWorkerError(
                    "oci-worker-scratch", "materializer worker scratch could not be created"
                ) from None
        remaining = float(timeout_seconds) - (time.monotonic() - started)
        if remaining <= 0:
            raise OCIHardWorkerError("oci-worker-timeout", "materializer deadline expired before worker start")
        request = OCIWorkerRequest(
            nonce=str(uuid.uuid4()),
            config_root=roots.config,
            state_root=roots.state,
            expected_store_id=store.identity,
            source_cas_root=source_cas_root,
            expected_source_cas_id=image.cas_id,
            source=image.image.source,
            occurrence=occurrence,
            key=key,
            key_digest=key.digest,
            packer_path=packer_path,
            packer_sha256=toolchain.identity.executable_digest.removeprefix("sha256:"),
            cpu_limit_seconds=min(3600, max(1, math.ceil(remaining))),
            pack_profile=pack_profile,
            no_force=no_force,
        )
        output, return_code, process = _spawn_and_exchange(
            request,
            scratch=scratch,
            timeout_seconds=remaining,
            grace_seconds=float(terminate_grace_seconds),
            register_worker=register_worker,
        )
        worker_reaped = True
        if time.monotonic() - started > float(timeout_seconds):
            raise OCIHardWorkerError(
                "oci-worker-timeout", "late materializer response was discarded", returncode=return_code
            )
        if return_code != 0:
            raise OCIHardWorkerError.terminated(return_code, "materializer worker terminated")
        if not output:
            raise OCIHardWorkerError(
                "oci-worker-empty-response", "materializer worker closed output without a response", returncode=0
            )
        try:
            response = OCIWorkerResponse.from_json_bytes(output)
        except OCIWorkerProtocolError:
            raise OCIHardWorkerError("oci-worker-protocol", "materializer worker response is invalid") from None
        _validate_worker_response_binding(response, request)
        if response.status == "failed":
            try:
                validate_worker_failure_code(response.error_category, response.failure_code)
                validate_worker_io_errno(response.failure_code, response.io_errno)
                validate_worker_operation_stage(response.operation_stage)
            except OCIWorkerProtocolError:
                raise OCIHardWorkerError("oci-worker-protocol", "materializer failure code is invalid") from None
            if response.error_category != "resource" and (
                response.failure_stage is not None or response.failure_errno is not None
            ):
                raise OCIHardWorkerError(
                    "oci-worker-protocol", "non-resource worker response carried resource failure details"
                )
            rejection = OCIHardWorkerError(
                f"oci-worker-{response.error_category}",
                (
                    _reported_worker_resource_detail(response)
                    if response.error_category == "resource"
                    else "materializer worker failed inside its isolated boundary"
                ),
                failure_code=response.failure_code,
                failure_stage=response.failure_stage,
                failure_errno=response.failure_errno,
                io_errno=response.io_errno,
                operation_stage=response.operation_stage,
            )
            # The canonical worker emits a bound response only after nested
            # preparation cleanup; unsettled children park without a response.
            worker_cleanup_verified = True
            raise rejection
        if response.result is None:
            raise OCIHardWorkerError("oci-worker-protocol", "materializer worker omitted its result")
        receipt = response.result.receipt
        if (
            receipt.store_id != request.expected_store_id
            or receipt.key_digest != request.key_digest
            or receipt.source_snapshot_binding_digest != occurrence.source_snapshot_binding_digest
            or receipt.source_image_digest != occurrence.source_image_digest
            or receipt.ordinal != occurrence.ordinal
        ):
            raise OCIHardWorkerError("oci-worker-protocol", "materializer worker receipt binding is invalid")
        worker_cleanup_verified = True
        return response.result
    except BaseException as exc:
        failure = exc
        if isinstance(exc, _WorkerBoundaryFailure):
            worker_reaped = exc.reaped
        raise
    finally:
        # Spawn registers directly into this owner before cancellation resumes.
        # Neither exception construction/delivery nor the except arm is an
        # ownership handoff; every exit goes through this final cleanup guard.
        with defer_web_cancellation(), defer_preparation_termination():
            if no_force and process is not None and failure is not None and not worker_cleanup_verified:
                # Nested discovery/packer sessions may outlive an abruptly exited
                # worker. Reaping its leader/group alone never grants scratch deletion.
                try:
                    if not worker_reaped:
                        _terminate_worker(process, float(terminate_grace_seconds), no_force=True)
                finally:
                    retain_preparation_custody(process, scratch, scratch_fd)
                raise PreparationToolHold(
                    "failed worker retains scratch/FD custody; cleanup is not proven"
                ) from failure
            if process is not None and not worker_reaped:
                try:
                    if process.poll() is None or _group_exists(process.pid):
                        worker_reaped = _terminate_worker(process, float(terminate_grace_seconds), no_force=no_force)
                    else:
                        worker_reaped = True
                except BaseException:
                    worker_reaped = False
                if not worker_reaped:
                    deferred_cleanup = True
                    if no_force:
                        retain_preparation_custody(process, scratch, scratch_fd)
                    else:
                        try:
                            _background_reap(process, scratch, scratch_fd, scratch_parent)
                        except BaseException:
                            if failure is not None:
                                failure.add_note(
                                    "worker reaper startup failed; cleanup is not confirmed; scratch requires proven termination"
                                )
                    if no_force:
                        raise PreparationToolHold(
                            "materializer worker/group retained; no next request permitted"
                        ) from failure
            if not deferred_cleanup and scratch is not None:
                if scratch_fd is not None:
                    _cleanup_scratch(scratch, scratch_fd, scratch_parent, no_force=no_force)
                else:
                    if no_force:
                        try:
                            shutil.rmtree(scratch)
                        except OSError:
                            retain_preparation_custody(scratch)
                            raise PreparationToolHold("materializer scratch cleanup is unknown") from None
                    else:
                        shutil.rmtree(scratch, ignore_errors=True)


def materialize_image_hard(
    image: SnapshottedOCIImage | SnapshottedOCIArchive,
    *,
    source_cas_root: Path,
    roots: StatePaths,
    store: OCIStore,
    packer_path: Path,
    toolchain: VerifiedSquashFSToolchain,
    timeout_seconds: float = 300.0,
    terminate_grace_seconds: float = 1.0,
    pack_profile: SquashFSPackProfile = SquashFSPackProfile.CANONICAL,
    on_layer: Callable[[MaterializationResult], None] | None = None,
    no_force: bool = False,
) -> OCIImageMaterializationReceipt:
    """Materialize every layer occurrence in order under one wall-clock deadline.

    Results are immutable cache entries, not runtime leases. The synchronous
    callback runs before the next occurrence and consumes the same deadline.
    Callback failures propagate; earlier cache entries remain available.
    Acquisition snapshots are filesystem inputs, not native launch authority;
    the original process is preserved even when it has no bootable command.
    """
    if type(no_force) is not bool:
        raise OCIHardWorkerError("oci-worker-input", "termination policy is invalid")
    if no_force:
        require_preparation_custody_owner()
    if not isinstance(image, (SnapshottedOCIImage, SnapshottedOCIArchive)):
        raise OCIHardWorkerError("oci-worker-input", "materializer image is invalid")
    if not isinstance(pack_profile, SquashFSPackProfile):
        raise OCIHardWorkerError("oci-worker-input", "materializer pack profile is invalid")
    if on_layer is not None and not callable(on_layer):
        raise OCIHardWorkerError("oci-worker-input", "materializer layer callback is invalid")
    for value in (timeout_seconds, terminate_grace_seconds):
        if not isinstance(value, (int, float)) or isinstance(value, bool) or not 0 < float(value) < float("inf"):
            raise OCIHardWorkerError("oci-worker-input", "materializer deadline is invalid")
    started = time.monotonic()
    results: list[MaterializationResult] = []
    for ordinal in range(len(image.layers)):
        remaining = float(timeout_seconds) - (time.monotonic() - started)
        if remaining <= 0:
            raise OCIHardWorkerError("oci-worker-timeout", "image materialization deadline expired")
        result = materialize_layer_hard(
            image,
            ordinal,
            source_cas_root=source_cas_root,
            roots=roots,
            store=store,
            packer_path=packer_path,
            toolchain=toolchain,
            timeout_seconds=remaining,
            terminate_grace_seconds=terminate_grace_seconds,
            pack_profile=pack_profile,
            no_force=no_force,
        )
        if time.monotonic() - started > float(timeout_seconds):
            raise OCIHardWorkerError("oci-worker-timeout", "late image materialization success was discarded")
        results.append(result)
        if on_layer is not None:
            on_layer(result)
        if time.monotonic() - started >= float(timeout_seconds):
            raise OCIHardWorkerError("oci-worker-timeout", "image materialization deadline expired")
    return OCIImageMaterializationReceipt(
        source_snapshot_binding_digest=image.binding_digest,
        source_image_digest=image.image.digest,
        root_descriptor=image.root.descriptor,
        manifest_digest=image.image.manifest_descriptor.digest,
        config_descriptor=image.config.descriptor,
        platform_os=image.image.platform.os,
        platform_architecture=image.image.platform.architecture,
        layer_descriptors=tuple(layer.descriptor for layer in image.layers),
        layer_diff_ids=tuple(layer.diff_id for layer in image.image.layers),
        process=image.image.config.process,
        results=tuple(results),
    )


__all__ = [
    "OCIHardWorkerError",
    "OCIImageMaterializationReceipt",
    "materialize_image_hard",
    "materialize_layer_hard",
]
