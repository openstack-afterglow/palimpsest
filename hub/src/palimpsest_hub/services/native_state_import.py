"""Read exact legacy snapshots under the standalone operation lock."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from palimpsest_local.cloud_env import HANDOFF_SCHEMA, NAME_RE, SCHEMA
from palimpsest_local.native_material import private_directory, read_private_at, write_private_at
from palimpsest_local.nova_native_cloud import _digest as legacy_digest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from palimpsest_hub.services.native_state_connection import (
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import canonical_json, digest

_MAX_LEGACY_STATE = 32 * 1024 * 1024
_HOLD_FILES = ("hub-sql-hold.json", "hub-settlement-pending.json")


def _pairs(pairs):
    value = {}
    for key, child in pairs:
        if key in value:
            raise ValueError
        value[key] = child
    return value


def _read_snapshot(parent: int) -> tuple[dict, str]:
    raw = read_private_at(parent, "state.json", maximum=_MAX_LEGACY_STATE)
    try:
        snapshot = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise NativeStateError("invalid legacy state snapshot; HOLD") from None
    if not isinstance(snapshot, dict):
        raise NativeStateError("invalid legacy state snapshot; HOLD")
    return snapshot, "sha256:" + hashlib.sha256(raw).hexdigest()


def _reject_constant(_value: str) -> None:
    raise ValueError


def _identity(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise NativeStateError("handoff requires canonical SQL identities")


@dataclass(frozen=True, slots=True)
class LegacySnapshot:
    directory: Path
    descriptor: int
    state: dict
    snapshot_digest: str
    hold_files: tuple[str, ...]

    def inventory(self) -> dict:
        """Return the standalone v1 recovery digests without projecting private file content."""
        native = self.state.get("native", {})
        try:
            preparation = native.get("preparation")
            history = self.state.get("history", [])
            if not isinstance(history, list) or not isinstance(native.get("runs", {}), dict):
                raise ValueError
            runs = native.get("runs", {})
            if any(not isinstance(run, dict) for run in runs.values()):
                raise ValueError
            failed = {
                name: run for name, run in runs.items() if run.get("outcome") != "success" or run.get("budget_exceeded")
            }
            if any(not isinstance(event, dict) for event in history):
                raise ValueError
            return {
                "schema": "palimpsest.native-legacy-inventory.v1",
                "snapshot_digest": self.snapshot_digest,
                "preparation_sha256": legacy_digest(preparation) if preparation is not None else None,
                "history_sha256": legacy_digest(
                    {"history": [event for event in history if event.get("role") in failed]}
                ),
                "runs": {name: legacy_digest(value) for name, value in failed.items()},
                "hold_files": list(self.hold_files),
            }
        except (ValueError, AttributeError, RecursionError):
            raise NativeStateError("legacy native journal shape is unverified; HOLD") from None

    def _publish_handoff(self, *, environment_id: str, import_id: str, reserved_snapshot_digest: str) -> None:
        """Mirror an acknowledged offline SQL reservation while the original flock is held."""
        tombstone = {
            "schema": HANDOFF_SCHEMA,
            "environment_id": _identity(environment_id),
            "import_id": _identity(import_id),
            "snapshot_digest": reserved_snapshot_digest,
        }
        current, current_digest = _read_snapshot(self.descriptor)
        if current == tombstone:
            return
        if (
            self.hold_files
            or _holds(self.descriptor)
            or current.get("schema") != SCHEMA
            or current.get("name") != self.directory.name
            or current_digest != self.snapshot_digest
            or reserved_snapshot_digest != self.snapshot_digest
        ):
            raise NativeStateError("legacy snapshot changed or is held; handoff refused")
        write_private_at(self.descriptor, "state.json", canonical_json(tombstone) + b"\n", replace=True)


def _holds(directory: int) -> tuple[str, ...]:
    hits = []
    for name in _HOLD_FILES:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        hits.append(name)
    return tuple(hits)


@contextmanager
def locked_legacy(directory: Path):
    if not NAME_RE.fullmatch(directory.name):
        raise NativeStateError("invalid legacy environment name")
    with private_directory(directory) as parent:
        lock = os.open("operation.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or (
                info.st_uid,
                info.st_gid,
                info.st_nlink,
                stat.S_IMODE(info.st_mode),
            ) != (os.geteuid(), os.getegid(), 1, 0o600):
                raise NativeStateError("legacy operation lock identity is unsafe; HOLD")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise NativeStateError("legacy writer has not drained; HOLD") from None
            snapshot, snapshot_digest = _read_snapshot(parent)
            if snapshot.get("schema") != HANDOFF_SCHEMA and (
                snapshot.get("schema") != SCHEMA or snapshot.get("name") != directory.name
            ):
                raise NativeStateError("legacy file does not belong to this environment; HOLD")
            yield LegacySnapshot(directory, parent, snapshot, snapshot_digest, _holds(parent))
        finally:
            os.close(lock)


_LEGACY_INSTANCE_FIELDS = (
    "id",
    "project_id",
    "created_by",
    "request_id",
    "request_digest",
    "profile",
    "profile_digest",
    "image_id",
    "manifest_digest",
    "run_id",
    "status",
    "server_id",
    "error_code",
)
_LEGACY_RESUME_FIELDS = ("project_id", "request_id", "instance_id", "request_digest", "approval_digest")
_MAX_ROWS = 10000
_STATUSES = frozenset({"creating", "retained", "resuming", "deleting", "deleted", "held", "error"})


async def _read_sql_history(connection: AsyncConnection, general_database: str) -> tuple[list[dict], list[dict]]:
    await require_mariadb(connection)
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", general_database) or general_database == NATIVE_DATABASE:
        raise NativeStateError("historical import requires the exact distinct ordinary Hub database")
    schema = f"`{general_database}`"
    results = []
    for fields, suffix, order in (
        (_LEGACY_INSTANCE_FIELDS, "instances", "id"),
        (_LEGACY_RESUME_FIELDS, "resume_requests", "project_id, request_id"),
    ):
        projection = ", ".join(fields) + ", TIMESTAMPDIFF(MICROSECOND, '1970-01-01', created_at) AS created_us"
        if suffix == "instances":
            projection += (
                ", TIMESTAMPDIFF(MICROSECOND, '1970-01-01', updated_at) AS updated_us, "
                "SHA2(journal_json, 256) AS legacy_journal_sha256, "
                "JSON_VALUE(spec_json, '$.request.name') AS display_name, "
                "JSON_EXTRACT(spec_json, '$.request.keep') = 'true' AS retain_requested"
            )
        rows = (
            (
                await connection.execute(
                    text(f"SELECT {projection} FROM {schema}.palimpsest_native_{suffix} ORDER BY {order} LIMIT :bound"),
                    {"bound": _MAX_ROWS + 1},
                )
            )
            .mappings()
            .all()
        )
        if len(rows) > _MAX_ROWS:
            raise NativeStateError("historical native SQL inventory exceeds the offline transaction bound")
        results.append([dict(row) for row in rows])
    return results[0], results[1]


def _history_evidence(instances: list[dict], resumes: list[dict]) -> dict:
    ids = {row["id"]: row for row in instances}
    creates = {(row["project_id"], row["request_id"]) for row in instances}
    for row in instances:
        _identity(row["id"])
        _identity(row["image_id"])
        _identity(row["request_id"])
        if row["server_id"] is not None:
            _identity(row["server_id"])
        if (
            not isinstance(row["display_name"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", row["display_name"])
            or row["retain_requested"] not in (0, 1)
            or row["status"] not in _STATUSES
            or any(not re.fullmatch(r"[0-9a-f]{32}", row[key]) for key in ("project_id", "created_by"))
            or any(
                not re.fullmatch(r"sha256:[0-9a-f]{64}", row[key])
                for key in ("request_digest", "manifest_digest", "profile_digest")
            )
            or row["created_us"] < 0
            or row["updated_us"] < row["created_us"]
        ):
            raise NativeStateError("legacy SQL native identity or projection is not verified")
    for row in resumes:
        owner = ids.get(row["instance_id"])
        _identity(row["request_id"])
        if (
            owner is None
            or owner["project_id"] != row["project_id"]
            or (row["project_id"], row["request_id"]) in creates
            or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", row[key]) for key in ("request_digest", "approval_digest"))
            or row["created_us"] < 0
        ):
            raise NativeStateError("legacy SQL resume request binding is not verified")
    return {
        "version": "legacy-native-sql-history-v1",
        "history_sha256": digest({"instances": instances, "resumes": resumes}),
        "instance_count": len(instances),
        "resume_count": len(resumes),
        "nonterminal_count": sum(row["status"] != "deleted" for row in instances),
    }


async def sql_history_inventory(connection: AsyncConnection, general_database: str) -> dict:
    return _history_evidence(*await _read_sql_history(connection, general_database))


async def import_sql_history(
    connection: AsyncConnection, general_database: str, *, import_id: str, expected_digest: str
) -> dict:
    """Reserve reviewed legacy SQL identities. Their journal bytes remain historical."""
    await require_mariadb(connection)
    import_id = _identity(import_id)
    if await connection.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("historical SQL import requires the dedicated native database")
    marker = (
        await connection.execute(
            text(
                "SELECT installation_id, custody_mode FROM palimpsest_native_state_schema "
                "WHERE singleton=1 AND schema_version=:version AND writer_protocol=:version FOR UPDATE"
            ),
            {"version": NATIVE_SCHEMA_VERSION},
        )
    ).one_or_none()
    if marker is None or marker.custody_mode not in {"offline", "importing"}:
        raise NativeStateError("historical SQL import is allowed only with native authority disabled")
    instances, resumes = await _read_sql_history(connection, general_database)
    evidence = _history_evidence(instances, resumes)
    if evidence["history_sha256"] != expected_digest:
        raise NativeStateError("legacy SQL native history differs from the reviewed snapshot")
    prior = (
        await connection.execute(
            text(
                "SELECT receipt_id, evidence_json FROM palimpsest_native_admin_receipts "
                "WHERE action='import-sql-history' AND installation_id=:installation LIMIT 1"
            ),
            {"installation": marker.installation_id},
        )
    ).one_or_none()
    if prior is not None:
        if prior.receipt_id == import_id and json.loads(prior.evidence_json) == evidence:
            return evidence
        raise NativeStateError("historical SQL import already bound to another receipt or snapshot")
    if instances:
        fields = ", ".join((*_LEGACY_INSTANCE_FIELDS, "display_name", "retain_requested"))
        parameters = ", ".join(f":{field}" for field in (*_LEGACY_INSTANCE_FIELDS, "display_name", "retain_requested"))
        await connection.execute(
            text(
                f"INSERT INTO palimpsest_native_instances ({fields}, historical, created_at, updated_at) "
                f"VALUES ({parameters}, TRUE, TIMESTAMPADD(MICROSECOND, :created_us, '1970-01-01'), "
                "TIMESTAMPADD(MICROSECOND, :updated_us, '1970-01-01'))"
            ),
            instances,
        )
    if resumes:
        fields = ", ".join(_LEGACY_RESUME_FIELDS)
        parameters = ", ".join(f":{field}" for field in _LEGACY_RESUME_FIELDS)
        await connection.execute(
            text(
                f"INSERT INTO palimpsest_native_resume_requests ({fields}, created_at) "
                f"VALUES ({parameters}, TIMESTAMPADD(MICROSECOND, :created_us, '1970-01-01'))"
            ),
            resumes,
        )
    await connection.execute(
        text(
            "UPDATE palimpsest_native_state_schema SET custody_mode='importing', revision=revision+1 WHERE singleton=1"
        )
    )
    await connection.execute(
        text(
            "INSERT INTO palimpsest_native_admin_receipts "
            "(receipt_id, installation_id, actor, action, receipt_digest, evidence_json, created_us) "
            "VALUES (:id, :installation, SUBSTRING_INDEX(USER(), '@', 1), 'import-sql-history', :digest, :evidence, "
            "CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED))"
        ),
        {
            "id": import_id,
            "installation": marker.installation_id,
            "digest": digest({"installation": marker.installation_id, "id": import_id, "evidence": evidence}),
            "evidence": canonical_json(evidence).decode(),
        },
    )
    await connection.commit()
    return evidence
