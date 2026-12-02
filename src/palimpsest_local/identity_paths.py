"""Pure composition identity policy using capture's protected definitions."""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import Literal

from . import oci_capture

IDENTITY_GLOBS = oci_capture._IDENTITY_GLOBS
BOUND_IDENTITY_PATHS = oci_capture._BOUND_IDENTITY_PATHS
# Capture declares the two machine IDs first and the user-configurable paths last.
MACHINE_ID_PATHS = BOUND_IDENTITY_PATHS[:2]
HOST_CONFIGURATION_PATHS = BOUND_IDENTITY_PATHS[2:]
_IDENTITY_ROOTS = frozenset(BOUND_IDENTITY_PATHS) | frozenset(
    pattern.split("*", 1)[0].rpartition("/")[0] if "*" in pattern else pattern for pattern in IDENTITY_GLOBS
)


def is_authorized_keys_path(path: str) -> bool:
    """Match capture's exact authorization-key basenames, without provenance."""
    return oci_capture._is_plausible_authorized_keys_path(path)


def matches_identity_globs(path: str) -> bool:
    """Apply the capture globs to the path and its ancestors; ``*`` can cross ``/``."""
    for pattern in IDENTITY_GLOBS:
        if "*" not in pattern:
            if path == pattern or path.startswith(pattern + "/"):
                return True
            continue
        prefix = path
        while True:
            if fnmatchcase(prefix, pattern):
                return True
            separator = prefix.rfind("/")
            if separator == -1:
                break
            prefix = prefix[:separator]
    return False


def classify_identity_path(path: str) -> Literal["refused", "finding"] | None:
    """Classify a normalized path for composition, without consulting provenance."""
    if any(path == item or path.startswith(item + "/") for item in MACHINE_ID_PATHS):
        return "refused"
    if any(is_authorized_keys_path(part) for part in path.split("/")) or matches_identity_globs(path):
        return "refused"
    if any(path == item or path.startswith(item + "/") for item in HOST_CONFIGURATION_PATHS):
        return "finding"
    return None


def is_identity_path(path: str) -> bool:
    return classify_identity_path(path) is not None


def covers_identity_path(path: str) -> bool:
    """Use fixed roots for ancestors; a listed auth key cannot exempt its parent directory."""
    return is_identity_path(path) or any(root == path or root.startswith(path + "/") for root in _IDENTITY_ROOTS)
