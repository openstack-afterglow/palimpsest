"""One-way native SQL activation from reviewed offline enrollment evidence."""

from __future__ import annotations

import hashlib
from contextlib import ExitStack
from pathlib import Path

from palimpsest_local.cloud_env import HANDOFF_SCHEMA
from palimpsest_local.native_material import IDENTIFIER, private_bytes
from palimpsest_local.nova_native_cloud import _digest as legacy_digest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from palimpsest_hub.config import NativeSQLProfile
from palimpsest_hub.services.native_state_connection import NATIVE_DATABASE, NativeStateError, require_mariadb
from palimpsest_hub.services.native_state_evidence import digest
from palimpsest_hub.services.native_state_import import (
    _DIGEST,
    _MAX_ROWS,
    _handoff_marker,
    _history_evidence,
    _identity,
    _insert_receipt,
    _match,
    _match_receipt,
    _object,
    _path,
    _read_sql_history,
    _receipt,
    _receipt_digest,
    _require,
    locked_legacy,
)

_ACTIVATE_SCHEMA = "palimpsest.native-activation.v1"
_PROOFS = {
    "candidate_release",
    "three_controller_qualification",
    "writer_fencing",
    "publication_mount",
    "namespace_layout",
    "paired_backup",
    "legacy_key_grant_exclusion",
}


def _qualification(path: Path, expected_digest: str, controllers: tuple[str, ...] | None) -> dict:
    raw = private_bytes(path, maximum=256 * 1024)
    _require(
        "sha256:" + hashlib.sha256(raw).hexdigest() == expected_digest,
        "qualification differs from the exact reviewed bytes",
    )
    value = _object(raw)
    _require(
        set(value) == {"schema", "installation_id", "controllers", "proofs", "publication", "profiles"}
        and value["schema"] == _ACTIVATE_SCHEMA
        and (controllers is None or value["controllers"] == list(controllers))
        and isinstance(value["proofs"], dict)
        and value["proofs"].keys() == _PROOFS
        and all(_match(_DIGEST, item) for item in value["proofs"].values())
        and isinstance(value["publication"], dict)
        and set(value["publication"]) == {"kind", "share_id", "export", "root", "fs_name", "data_pool"}
        and value["publication"]["kind"] == "manila-namespace-v1"
        and isinstance(value["profiles"], dict)
        and 1 <= len(value["profiles"]) <= 64,
        "activation requires reviewed exact publication and three-controller qualification evidence",
    )
    _identity(value["installation_id"])
    return value


def _profiles(qualification: dict) -> dict:
    selected = {}
    publication = qualification["publication"]
    for alias, entry in qualification["profiles"].items():
        _require(
            _match(IDENTIFIER, alias)
            and isinstance(entry, dict)
            and set(entry) == {"directory", "handoff_receipt_id", "profile"},
            "activation profile is not bound to exact handoff evidence",
        )
        profile = NativeSQLProfile.model_validate(entry["profile"])
        _require(
            profile.enabled
            and profile.environment_id not in selected
            and publication
            == {
                "kind": "manila-namespace-v1",
                "share_id": profile.share_id,
                "export": profile.export,
                "root": str(profile.publication_root),
                "fs_name": profile.ceph_fs_name,
                "data_pool": profile.ceph_data_pool,
            },
            "activation profile does not bind the qualified publication root, share, and filesystem",
        )
        selected[profile.environment_id] = (
            profile,
            _path(entry["directory"]),
            _identity(entry["handoff_receipt_id"]),
            alias,
        )
    _require(
        len({item[1] for item in selected.values()}) == len(selected), "activation legacy directory aliases collide"
    )
    return selected


async def _check_history(connection: AsyncConnection, general_database: str, installation: str, paths: dict) -> None:
    instances, restores = await _read_sql_history(connection, general_database)
    current = _history_evidence(instances, restores)
    prior = await connection.scalar(
        text(
            "SELECT evidence_json FROM palimpsest_native_admin_receipts "
            "WHERE installation_id=:installation AND action='import-sql-history' LIMIT 1"
        ),
        {"installation": installation},
    )
    _require(
        prior is not None and _object(prior) == current and current["nonterminal_count"] == 0,
        "activation requires unchanged and fully drained historical SQL import",
    )
    bindings = (
        (
            await connection.execute(
                text(
                    f"SELECT id, environment_digest FROM `{general_database}`.palimpsest_native_instances "
                    "ORDER BY id LIMIT :bound"
                ),
                {"bound": _MAX_ROWS + 1},
            )
        )
        .tuples()
        .all()
    )
    _require(
        {identity for identity, _ in bindings} == {row["id"] for row in instances},
        "activation historical SQL inventory changed",
    )
    scopes = {key: [] for key in paths}
    for identity, scope in bindings:
        _require(scope in scopes, "activation has unattributed historical SQL scopes")
        scopes[scope].append(identity)
    _require(
        all(digest(identities) == paths[scope] for scope, identities in scopes.items()),
        "activation historical SQL scope differs from the completed handoff",
    )


async def activate_enrollment(
    connection: AsyncConnection,
    general_database: str,
    *,
    qualification_path: Path,
    expected_digest: str,
    receipt_id: str,
    controllers: tuple[str, ...],
) -> dict:
    await require_mariadb(connection)
    _require(await connection.scalar(text("SELECT DATABASE()")) == NATIVE_DATABASE, "native SQL database required")
    receipt_id = _identity(receipt_id)
    qualification = _qualification(qualification_path, expected_digest, controllers)
    selected = _profiles(qualification)
    installation = qualification["installation_id"]
    evidence = {
        "installation_id": installation,
        "qualification_digest": expected_digest,
        "environment_id": None,
        "profiles": {alias: digest(profile.model_dump(mode="json")) for profile, _, _, alias in selected.values()},
    }
    result = evidence | {
        "receipt_id": receipt_id,
        "custody_mode": "sql_active",
        "receipt_digest": _receipt_digest(installation, receipt_id, "activate", evidence),
    }
    with ExitStack() as stack:
        snapshots = {
            key: stack.enter_context(locked_legacy(directory))
            for key, (_, directory, _, _) in sorted(selected.items(), key=lambda item: str(item[1][1]))
        }
        active = (
            await connection.execute(
                text(
                    "SELECT installation_id, activation_receipt FROM palimpsest_native_state_schema "
                    "WHERE singleton=1 AND custody_mode='sql_active'"
                )
            )
        ).one_or_none()
        if active is not None:
            _require(
                active.installation_id == installation and active.activation_receipt == result["receipt_digest"],
                "native SQL is already active under a different qualification",
            )
            prior = await _receipt(connection, receipt_id)
            _match_receipt(prior, installation, receipt_id, "activate", evidence)
        else:
            _require(await _handoff_marker(connection) == installation, "native activation installation differs")
        rows = (
            (
                await connection.execute(
                    text(
                        "SELECT e.environment_id, e.project_id, e.user_id, e.share_id, e.export_path, e.legacy_path_digest, "
                        "e.preparation_generation, e.state, e.operation_id, p.credential_generation, p.preparation_digest, "
                        "e.grant_id, "
                        "g.state AS grant_state, a.cleanup_expires_us > "
                        "CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED) AS grant_cleanup_open "
                        "FROM palimpsest_native_environments e "
                        "LEFT JOIN palimpsest_native_preparations p ON p.environment_id=e.environment_id "
                        "AND p.generation=e.preparation_generation "
                        "LEFT JOIN palimpsest_native_grant_usage g ON g.environment_id=e.environment_id AND g.grant_id=e.grant_id "
                        "LEFT JOIN palimpsest_native_grants a ON a.environment_id=g.environment_id AND a.grant_id=g.grant_id "
                        "ORDER BY e.environment_id LIMIT 65"
                    )
                )
            )
            .mappings()
            .all()
        )
        _require(
            {row["environment_id"] for row in rows} == selected.keys(),
            "activation profiles must cover every reserved environment",
        )
        paths = {}
        for row in rows:
            environment_id = row["environment_id"]
            profile, directory, handoff_id, _ = selected[environment_id]
            snapshot = snapshots[environment_id]
            handoff = await _receipt(connection, handoff_id)
            _require(handoff is not None, "activation is missing a completed handoff receipt")
            completed = _object(handoff.evidence_json)
            _match_receipt(handoff, installation, handoff_id, "complete-handoff", completed)
            tombstone = {
                "schema": HANDOFF_SCHEMA,
                "environment_id": environment_id,
                "import_id": completed.get("import_id"),
                "snapshot_digest": completed.get("snapshot_digest"),
            }
            path_digest = legacy_digest({"root": str(directory.parent), "environment": directory.name})
            _require(
                row["legacy_path_digest"] == path_digest
                and path_digest not in paths
                and row["project_id"] == profile.project_id
                and row["user_id"] == profile.user_id
                and row["share_id"] == profile.share_id
                and row["export_path"] == profile.export
                and row["preparation_generation"] == profile.preparation_generation
                and row["credential_generation"] == profile.credentials_generation
                and completed.get("environment_id") == environment_id
                and completed.get("receipt_id") == handoff_id
                and completed.get("preparation_digest") == row["preparation_digest"]
                and _match(_DIGEST, completed.get("legacy_scope_digest"))
                and completed.get("tombstone_digest") == digest(tombstone)
                and snapshot.state == tombstone
                and not snapshot.hold_files,
                "activation profile, worker preparation, or standalone tombstone differs from completed handoff",
            )
            if active is None:
                # Activation establishes custody, not run authority. Imported preparations carry no certificate
                # validity, so a selected grant must first be suspended, revoked or past its cleanup window.
                _require(
                    row["state"] == "disabled"
                    and row["operation_id"] is None
                    and (
                        row["grant_id"] is None
                        or row["grant_state"] in {"suspended", "revoked", "historical"}
                        or (row["grant_state"] == "eligible" and row["grant_cleanup_open"] == 0)
                    ),
                    "activation requires a drained environment without an open selected SQL grant",
                )
            paths[path_digest] = completed["legacy_scope_digest"]
        if active is not None:
            return result
        await _check_history(connection, general_database, installation, paths)
        key_id = await connection.scalar(
            text(
                "SELECT k.key_id FROM palimpsest_native_journal_keys k JOIN palimpsest_native_state_schema s "
                "ON k.epoch=s.journal_epoch WHERE s.singleton=1 AND k.cutoff IS NULL"
            )
        )
        _require(key_id is not None, "native activation requires an installed SQL journal key epoch")
        for table, predicate in (("operations", "1=1"), ("effects", "1=1"), ("instances", "NOT historical")):
            present = await connection.scalar(
                text(f"SELECT 1 FROM palimpsest_native_{table} WHERE {predicate} LIMIT 1")
            )
            if present is not None:
                raise NativeStateError("activation found unexpected native SQL execution history")
        await _insert_receipt(connection, installation, receipt_id, "activate", evidence)
        await connection.execute(
            text(
                "INSERT INTO palimpsest_native_bindings "
                "(environment_id, profile_alias, profile_digest, manifest_digest, receipt_digest) "
                "VALUES (:environment, :alias, :profile, :manifest, :receipt)"
            ),
            [
                {
                    "environment": environment,
                    "alias": alias,
                    "profile": evidence["profiles"][alias],
                    "manifest": profile.manifest_digest,
                    "receipt": result["receipt_digest"],
                }
                for environment, (profile, _, _, alias) in selected.items()
            ],
        )
        await connection.execute(text("UPDATE palimpsest_native_environments SET state='ready', revision=revision+1"))
        await connection.execute(
            text(
                "UPDATE palimpsest_native_admission_mutex SET revision=revision+1 WHERE name='build-api:native-admission'"
            )
        )
        await connection.execute(
            text(
                "UPDATE palimpsest_native_state_schema SET custody_mode='sql_active', activation_receipt=:receipt, "
                "revision=revision+1 WHERE singleton=1"
            ),
            {"receipt": result["receipt_digest"]},
        )
        await connection.commit()
    return result
