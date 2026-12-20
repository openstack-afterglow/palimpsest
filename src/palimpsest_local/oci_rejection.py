"""Bounded owner-local diagnostics, never run ownership or cleanup authority."""

from __future__ import annotations

import fcntl
import json
import os
import stat
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from .errors import PalimpsestError
from .oci_worker_protocol import (
    OCI_WORKER_ERROR_CATEGORIES,
    OCI_WORKER_FAILURE_ERRNOS,
    OCI_WORKER_FAILURE_STAGES,
    validate_worker_failure_code,
    validate_worker_io_errno,
    validate_worker_operation_stage,
)

_PARENT = {
    "exit",
    "signal",
    "empty-response",
    "protocol",
    "timeout",
    "interrupted",
    "scratch",
    "input",
    "spawn",
    "image-receipt",
    "pre-worker-request",
    "pre-worker-source",
    "pre-worker-host",
    "pre-worker-image",
    "pre-worker-registry-auth",
    "pre-worker-registry-tls",
    "pre-worker-registry-network",
    "pre-worker-registry-not-found",
    "pre-worker-host-preflight",
}
_FILE = "oci-launch-rejections-v1.json"
_LIMIT = 32


@dataclass(frozen=True, slots=True)
class Diagnostic:
    error_category: str
    failure_code: str | None = None
    operation_stage: str | None = None
    failure_stage: str | None = None
    failure_errno: int | None = None
    io_errno: int | None = None
    returncode: int | None = None

    def __post_init__(self):
        category = self.error_category
        if type(category) is not str or category not in (OCI_WORKER_ERROR_CATEGORIES | _PARENT):
            raise ValueError("invalid diagnostic category")
        validate_worker_failure_code(category, self.failure_code)
        validate_worker_operation_stage(self.operation_stage)
        validate_worker_io_errno(self.failure_code, self.io_errno)
        if self.failure_stage is not None and (
            category != "resource"
            or type(self.failure_stage) is not str
            or self.failure_stage not in OCI_WORKER_FAILURE_STAGES
        ):
            raise ValueError("invalid diagnostic stage")
        if self.failure_errno is not None and (
            self.failure_stage is None
            or type(self.failure_errno) is not int
            or self.failure_errno not in OCI_WORKER_FAILURE_ERRNOS
        ):
            raise ValueError("invalid diagnostic errno")
        rc = self.returncode
        if rc is not None and (type(rc) is not int or not -127 <= rc <= 255):
            raise ValueError("invalid diagnostic return code")
        if (category == "signal" and not (rc is not None and rc < 0)) or (
            category == "exit" and not (rc is not None and rc > 0)
        ):
            raise ValueError("inconsistent diagnostic return code")

    def text(self) -> str:
        return " ".join(f"{k}={v}" for k, v in self.record().items() if v is not None)

    def record(self):
        category = self.error_category
        fallback = (
            category
            if category.startswith("pre-worker-")
            else "oci-" + ("" if category == "image-receipt" else "worker-") + category
        )
        return {"code": self.failure_code or fallback, **asdict(self)}


@contextmanager
def rejection_phase(category):
    """Annotate a pre-reservation rejection without replacing the original exception."""
    try:
        yield
    except OSError:
        if category is None:
            raise
        error = PalimpsestError("OCI preparation failed")
        error.diagnostic = Diagnostic(category)
        raise error from None
    except PalimpsestError as exc:
        if category is not None and not hasattr(exc, "diagnostic"):
            from .registry_intake import (
                RegistryAuthenticationError,
                RegistryImageNotFoundError,
                RegistryNetworkError,
                RegistryTLSError,
            )
            from .runtime_types import RuntimePreflightError

            category = {
                RegistryAuthenticationError: "pre-worker-registry-auth",
                RegistryTLSError: "pre-worker-registry-tls",
                RegistryNetworkError: "pre-worker-registry-network",
                RegistryImageNotFoundError: "pre-worker-registry-not-found",
                RuntimePreflightError: "pre-worker-host-preflight",
            }.get(type(exc), category)
            exc.diagnostic = Diagnostic(category)
        raise


@contextmanager
def _directory(path, *, create=False):
    from .host_journal import open_diagnostic_directory

    fd = open_diagnostic_directory(path, create=create)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("unsafe rejection directory")
        yield fd
    finally:
        os.close(fd)


def _load(fd):
    from .native_material import read_private_at

    try:
        raw = read_private_at(fd, _FILE, maximum=32768)
    except FileNotFoundError:
        return []
    rows = json.loads(raw)
    if type(rows) is not list or len(rows) > _LIMIT:
        raise ValueError("invalid rejection history")
    validated = []
    for row in rows:
        if type(row) is not dict:
            raise ValueError("invalid rejection record")
        fields = dict(row)
        fields.pop("code", None)
        record = Diagnostic(**fields).record()
        if record != row:
            raise ValueError("invalid rejection record")
        validated.append(record)
    return validated


def recent_rejections(state):
    try:
        with _directory(state) as fd:
            return _load(fd)
    except FileNotFoundError:
        return []
    except (PalimpsestError, OSError, ValueError, TypeError, RecursionError):
        raise PalimpsestError("OCI rejection history unavailable") from None


def _lock(fd, *, seconds=0.05):
    """Bounded wait so two campaign runs failing together both get recorded."""
    deadline = time.monotonic() + seconds
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.002)


def record_rejection(state, diagnostic):
    from .native_material import write_private_at

    try:
        with _directory(state, create=True) as fd:
            _lock(fd)
            rows = [diagnostic.record(), *_load(fd)[: _LIMIT - 1]]
            write_private_at(fd, _FILE, json.dumps(rows).encode(), replace=True)
        return True
    except (PalimpsestError, OSError, ValueError, TypeError, RecursionError):
        return False
