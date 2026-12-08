"""Offline native binding migration and operator-audited manifest pinning."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from palimpsest_hub.config import NativeSQLProfile
from palimpsest_hub.native_state_schema import _DB_NAME, _TABLES, _ddl, _publication_reference, grant_schema_projection
from palimpsest_hub.services.native_state_activation import _profiles, _qualification
from palimpsest_hub.services.native_state_admission import _SHA, _UUID, install_admission_routines
from palimpsest_hub.services.native_state_connection import (
    NATIVE_DATABASE,
    NATIVE_DEFINER,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_grants import (
    NATIVE_INNER_DEFINER,
    NativeGrantBindingError,
    install_grant_routine,
)
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE, OPERATOR_USER
from palimpsest_hub.services.native_state_import import _identity, _match_receipt, _object, _receipt, _require
from palimpsest_hub.services.native_state_rotation import _drain_checks

_GRANT_OPEN = (
    "e.grant_id IS NOT NULL AND NOT EXISTS (SELECT 1 FROM palimpsest_native_grants g "
    "JOIN palimpsest_native_grant_usage u ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id "
    "WHERE g.environment_id=e.environment_id AND g.grant_id=e.grant_id AND (u.state<>'eligible' "
    "OR g.cleanup_expires_us<=CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED)))"
)
_GRANT_REFUSAL = "binding upgrade requires every selected grant to be suspended, revoked or past cleanup"


async def upgrade_binding(
    ddl: AsyncConnection, general_database: str, *, qualification_path: Path, expected_digest: str
) -> dict:
    """Seed an active pre-binding ledger from its exact activation qualification."""
    await require_mariadb(ddl)
    _require(await ddl.scalar(text("SELECT DATABASE()")) == NATIVE_DATABASE, "native SQL database required")
    active = (
        await ddl.execute(
            text(
                "SELECT s.installation_id, r.receipt_id, r.receipt_digest, r.evidence_json "
                "FROM palimpsest_native_state_schema s JOIN palimpsest_native_admin_receipts r "
                "ON r.installation_id=s.installation_id AND r.receipt_digest=s.activation_receipt "
                "AND r.action='activate' WHERE s.singleton=1 AND s.custody_mode='sql_active' "
                "AND s.schema_version=:version AND s.writer_protocol=:version"
            ),
            {"version": NATIVE_SCHEMA_VERSION},
        )
    ).one_or_none()
    _require(active is not None, "binding upgrade requires active native SQL with its activation receipt")
    _require(
        _object(active.evidence_json).get("qualification_digest") == expected_digest,
        "qualification digest differs from the activation receipt",
    )
    qualification = _qualification(qualification_path, expected_digest, None)
    selected = _profiles(qualification)
    profiles = {alias: digest(profile.model_dump(mode="json")) for profile, _, _, alias in selected.values()}
    _match_receipt(
        await _receipt(ddl, active.receipt_id),
        active.installation_id,
        active.receipt_id,
        "activate",
        {
            "environment_id": None,
            "installation_id": qualification["installation_id"],
            "qualification_digest": expected_digest,
            "profiles": profiles,
        },
    )
    _require(qualification["installation_id"] == active.installation_id, "qualification installation differs")
    await _publication_reference(ddl, general_database)
    # MariaDB DDL commits implicitly; refuse open run authority before creating the binding table.
    _require(
        not await ddl.scalar(text(f"SELECT 1 FROM palimpsest_native_environments e WHERE {_GRANT_OPEN} LIMIT 1")),
        _GRANT_REFUSAL,
    )
    if not await ddl.scalar(
        text(
            "SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() "
            "AND TABLE_NAME='palimpsest_native_bindings' AND TABLE_TYPE='BASE TABLE'"
        )
    ):
        await ddl.execute(text(_ddl("bindings", _TABLES["bindings"])))
    rows = (
        await ddl.execute(
            text(
                "SELECT e.environment_id, e.project_id, e.user_id, e.share_id, e.export_path, e.preparation_generation, "
                "p.credential_generation, b.profile_alias, b.profile_digest, b.manifest_digest, b.image_id, "
                f"b.receipt_digest, b.revision, ({_GRANT_OPEN}) AS grant_open FROM palimpsest_native_environments e "
                "LEFT JOIN palimpsest_native_preparations p ON p.environment_id=e.environment_id "
                "AND p.generation=e.preparation_generation "
                "LEFT JOIN palimpsest_native_bindings b ON b.environment_id=e.environment_id "
                "ORDER BY e.environment_id LIMIT 65 FOR UPDATE"
            )
        )
    ).all()
    _require({row.environment_id for row in rows} == selected.keys(), "qualification must cover every SQL environment")
    _require(all(row.grant_open == 0 for row in rows), _GRANT_REFUSAL)
    missing = []
    for row in rows:
        profile, _, _, alias = selected[row.environment_id]
        _require(
            (
                row.project_id,
                row.user_id,
                row.share_id,
                row.export_path,
                row.preparation_generation,
                row.credential_generation,
            )
            == (
                profile.project_id,
                profile.user_id,
                profile.share_id,
                profile.export,
                profile.preparation_generation,
                profile.credentials_generation,
            ),
            "SQL environment differs from its activation qualification",
        )
        if row.profile_alias is None:
            missing.append(
                {
                    "environment": row.environment_id,
                    "alias": alias,
                    "profile": profiles[alias],
                    "manifest": profile.manifest_digest,
                    "receipt": active.receipt_digest,
                }
            )
        else:
            _require(
                (
                    row.profile_alias,
                    row.profile_digest,
                    row.manifest_digest,
                    row.image_id,
                    row.receipt_digest,
                    row.revision,
                )
                == (alias, profiles[alias], profile.manifest_digest, None, active.receipt_digest, 0),
                "existing native binding differs from the activation qualification",
            )
    if missing:
        await ddl.execute(
            text(
                "INSERT INTO palimpsest_native_bindings "
                "(environment_id, profile_alias, profile_digest, manifest_digest, receipt_digest) "
                "VALUES (:environment, :alias, :profile, :manifest, :receipt)"
            ),
            missing,
        )
    # MariaDB routine DDL commits implicitly. Complete the verified seed before replacing entry points.
    await ddl.commit()
    await grant_schema_projection(ddl)
    await install_grant_routine(ddl, install_recovery=False)
    await install_admission_routines(ddl, general_database)
    return {"installation_id": active.installation_id, "profiles": profiles, "receipt_digest": active.receipt_digest}


_ROUTINE = "palimpsest_native_bind_manifest"
_IMAGE_ROUTINE = "palimpsest_native_read_bind_image"
_PREFIX = "native bind-manifest"
_CLEANUP_OPEN = "a selected or linked grant cleanup window is still open"
_DRAIN_CHECKS = (
    *_drain_checks("p_environment", "v_generation", "v_grant"),
    (
        """EXISTS (SELECT 1 FROM palimpsest_native_grants g LEFT JOIN palimpsest_native_grant_usage u
         ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id WHERE g.environment_id=p_environment
         AND (g.grant_id=v_grant OR JSON_CONTAINS_PATH(g.approval_json,'one','$.cleanup_of_grant_id'))
         AND (u.state IS NULL OR (u.state NOT IN ('revoked','historical') AND g.cleanup_expires_us>v_now)))""",
        _CLEANUP_OPEN,
    ),
)
_DRAIN = "\n".join(
    f"    IF {condition} THEN\n        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: {message}';\n    END IF;"
    for condition, message in _DRAIN_CHECKS
)
_REFUSALS = frozenset(
    {f"{_PREFIX}: {message}" for _, message in _DRAIN_CHECKS}
    | {
        f"{_PREFIX}: {message}"
        for message in (
            "invalid command or named operator",
            "profile may change only the manifest digest",
            "requires active native SQL",
            "receipt conflicts with the exact replay",
            "requires a drained environment",
            "previous profile differs from its binding",
            "image is unreadable or differs from the reviewed manifest",
        )
    }
)


def _bind_routine(general_database: str, definer: str) -> str:
    return f"""
CREATE DEFINER={definer} PROCEDURE {_ROUTINE}(
    IN p_database VARCHAR(64), IN p_environment CHAR(36), IN p_image CHAR(36), IN p_receipt CHAR(36),
    IN p_old LONGTEXT CHARACTER SET utf8mb4, IN p_new LONGTEXT CHARACTER SET utf8mb4
) SQL SECURITY DEFINER MODIFIES SQL DATA
binding: BEGIN
    DECLARE v_actor VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(),'@',1);
    DECLARE v_installation CHAR(36);
    DECLARE v_state VARCHAR(16);
    DECLARE v_operation CHAR(36);
    DECLARE v_grant VARCHAR(64);
    DECLARE v_project CHAR(32);
    DECLARE v_user CHAR(32);
    DECLARE v_generation VARCHAR(64);
    DECLARE v_profile CHAR(71);
    DECLARE v_manifest CHAR(71);
    DECLARE v_old CHAR(71);
    DECLARE v_new CHAR(71);
    DECLARE v_visibility VARCHAR(16);
    DECLARE v_image_project VARCHAR(64) CHARACTER SET utf8mb4;
    DECLARE v_created_by VARCHAR(128) CHARACTER SET utf8mb4;
    DECLARE v_storage CHAR(64);
    DECLARE v_old_manifest CHAR(71);
    DECLARE v_evidence LONGTEXT CHARACTER SET utf8mb4;
    DECLARE v_receipt CHAR(71);
    DECLARE v_receipt_actor VARCHAR(128);
    DECLARE v_receipt_environment CHAR(36);
    DECLARE v_receipt_installation CHAR(36);
    DECLARE v_receipt_action VARCHAR(64);
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
    IF v_actor NOT REGEXP BINARY '^{OPERATOR_USER.pattern}$' OR NOT COALESCE(
        BINARY p_database=BINARY '{general_database}' AND p_environment REGEXP BINARY '{_UUID}'
        AND p_image REGEXP BINARY '{_UUID}' AND p_receipt REGEXP BINARY '{_UUID}'
        AND OCTET_LENGTH(p_old) BETWEEN 2 AND 65536 AND OCTET_LENGTH(p_new) BETWEEN 2 AND 65536
        AND JSON_VALID(p_old) AND JSON_VALID(p_new),FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: invalid command or named operator';
    END IF;
    SET v_manifest=JSON_VALUE(p_new,'$.manifest_digest');
    IF NOT COALESCE(v_manifest REGEXP BINARY '{_SHA}'
        AND JSON_TYPE(p_old)='OBJECT' AND JSON_TYPE(p_new)='OBJECT'
        AND BINARY JSON_COMPACT(JSON_SET(p_old,'$.manifest_digest',v_manifest))=BINARY p_new,FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: profile may change only the manifest digest';
    END IF;
    SET v_old=CONCAT('sha256:',SHA2(p_old,256)), v_new=CONCAT('sha256:',SHA2(p_new,256));
    SELECT s.installation_id INTO v_installation FROM palimpsest_native_state_schema s
        JOIN palimpsest_native_admin_receipts r ON r.installation_id=s.installation_id
          AND r.receipt_digest=s.activation_receipt AND r.action='activate'
        WHERE s.singleton=1 AND s.custody_mode='sql_active' AND s.schema_version={NATIVE_SCHEMA_VERSION}
          AND s.writer_protocol={NATIVE_SCHEMA_VERSION} FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: requires active native SQL';
    END IF;
    SELECT receipt_digest, actor, environment_id, installation_id, action, evidence_json
        INTO v_receipt, v_receipt_actor, v_receipt_environment, v_receipt_installation, v_receipt_action, v_evidence
        FROM palimpsest_native_admin_receipts WHERE receipt_id=p_receipt;
    IF v_receipt IS NOT NULL THEN
        IF NOT COALESCE(v_receipt_installation=v_installation AND v_receipt_action='bind-manifest'
            AND BINARY v_receipt_actor=BINARY v_actor AND v_receipt_environment=p_environment
            AND BINARY JSON_VALUE(v_evidence,'$.image_id')=BINARY p_image
            AND BINARY JSON_VALUE(v_evidence,'$.old_profile_digest')=BINARY v_old
            AND BINARY JSON_VALUE(v_evidence,'$.new_profile_digest')=BINARY v_new
            AND BINARY v_receipt=BINARY CONCAT('sha256:',SHA2(CONCAT(v_installation,p_environment,p_receipt,
                'bind-manifest',v_actor,v_evidence),256)),FALSE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: receipt conflicts with the exact replay';
        END IF;
        SELECT v_receipt AS receipt_digest,v_evidence AS evidence_json;
        LEAVE binding;
    END IF;
    SELECT state,operation_id,grant_id,project_id,user_id,preparation_generation
        INTO v_state,v_operation,v_grant,v_project,v_user,v_generation
        FROM palimpsest_native_environments WHERE environment_id=p_environment FOR UPDATE;
    SELECT profile_digest,manifest_digest INTO v_profile,v_old_manifest
        FROM palimpsest_native_bindings WHERE environment_id=p_environment FOR UPDATE;
    IF v_state IS NULL OR v_state NOT IN ('ready','disabled') OR v_operation IS NOT NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: requires a drained environment';
    END IF;
{_DRAIN}
    IF NOT (BINARY v_profile <=> BINARY v_old)
       OR NOT (BINARY v_old_manifest <=> BINARY JSON_VALUE(p_old,'$.manifest_digest')) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: previous profile differs from its binding';
    END IF;
    CALL {_IMAGE_ROUTINE}(p_image,v_manifest,v_project,v_user,v_visibility,v_image_project,v_created_by,v_storage);
    IF v_storage IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='{_PREFIX}: image is unreadable or differs from the reviewed manifest';
    END IF;
    SET v_evidence=JSON_OBJECT('image_id',p_image,'manifest_digest',v_manifest,'storage_binding_sha256',v_storage,
        'visibility',v_visibility,'project_id',v_image_project,'created_by',v_created_by,
        'old_profile_digest',v_old,'new_profile_digest',v_new);
    SET v_receipt=CONCAT('sha256:',SHA2(CONCAT(v_installation,p_environment,p_receipt,
        'bind-manifest',v_actor,v_evidence),256));
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us)
        VALUES (p_receipt,v_installation,p_environment,v_actor,'bind-manifest',v_receipt,v_evidence,v_now);
    UPDATE palimpsest_native_bindings SET manifest_digest=v_manifest,image_id=p_image,profile_digest=v_new,
        receipt_digest=v_receipt,revision=revision+1 WHERE environment_id=p_environment;
    SELECT v_receipt AS receipt_digest,v_evidence AS evidence_json;
END
"""


async def install_bind_manifest_routine(ddl: AsyncConnection, general_database: str) -> None:
    await require_mariadb(ddl)
    _require(await ddl.scalar(text("SELECT DATABASE()")) == NATIVE_DATABASE, "native SQL database required")
    target, _, _ = await _publication_reference(ddl, general_database)
    definer = f"'{NATIVE_INNER_DEFINER}'@'%'"
    reader = f"'{NATIVE_DEFINER}'@'%'"
    for suffix, privileges in {
        "state_schema": "SELECT (singleton, installation_id, activation_receipt, custody_mode, schema_version, writer_protocol)",
        "admin_receipts": "SELECT (receipt_id, receipt_digest, actor, environment_id, installation_id, action, evidence_json), INSERT",
        "environments": "SELECT (environment_id, state, operation_id, grant_id, project_id, user_id, "
        "preparation_generation)",
        "bindings": "SELECT (environment_id, profile_digest, manifest_digest, revision), "
        "UPDATE (manifest_digest, image_id, profile_digest, receipt_digest, revision)",
        "instances": "SELECT (id, environment_id, status, server_id, preparation_generation, historical, run_id)",
        "operations": "SELECT (id, instance_id, environment_id, phase, fence, receipt_digest, settlement_digest, "
        "settlement_json)",
        "effects": "SELECT (operation_id, state, receipt_digest)",
        "resources": "SELECT (environment_id, run_id, state)",
        "resume_requests": "SELECT (instance_id, terminal_status, terminal_receipt_digest)",
        "grants": "SELECT (environment_id, grant_id, approval_json, expires_us, cleanup_expires_us)",
        "grant_usage": "SELECT (environment_id, grant_id, state)",
    }.items():
        await ddl.execute(text(f"GRANT {privileges} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {definer}"))
    await ddl.execute(
        text(
            f"GRANT SELECT (id, visibility, project_id, created_by, manifest_digest, storage_binding_json) ON {target} TO {reader}"
        )
    )
    await ddl.execute(text(f"CREATE ROLE IF NOT EXISTS {OPERATOR_ROLE}"))
    routine = f"{NATIVE_DATABASE}.{_ROUTINE}"
    await ddl.execute(text(f"DROP PROCEDURE IF EXISTS {routine}"))
    await ddl.execute(text(f"DROP PROCEDURE IF EXISTS {NATIVE_DATABASE}.{_IMAGE_ROUTINE}"))
    # Keep the ordinary image read in the ordinary definer; the native writer cannot read across schemas.
    await ddl.execute(
        text(f"""
CREATE DEFINER={reader} PROCEDURE {_IMAGE_ROUTINE}(
    IN p_image CHAR(36), IN p_manifest CHAR(71), IN p_project CHAR(32), IN p_user CHAR(32),
    OUT o_visibility VARCHAR(16), OUT o_project VARCHAR(64) CHARACTER SET utf8mb4,
    OUT o_created_by VARCHAR(128) CHARACTER SET utf8mb4, OUT o_storage CHAR(64)
) SQL SECURITY DEFINER READS SQL DATA
BEGIN
    SELECT visibility,project_id,created_by,SHA2(storage_binding_json,256)
        INTO o_visibility,o_project,o_created_by,o_storage FROM {target}
        WHERE id=p_image AND BINARY id=BINARY p_image AND BINARY manifest_digest=BINARY p_manifest
          AND p_user<>'' AND p_project<>'' AND (BINARY visibility='public'
            OR (BINARY visibility='private' AND BINARY created_by=BINARY p_user)
            OR (BINARY visibility='internal' AND BINARY project_id=BINARY p_project)) LOCK IN SHARE MODE;
END
""")
    )
    await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.{_IMAGE_ROUTINE} TO {reader}, {definer}"))
    await ddl.execute(text(_bind_routine(general_database, definer)))
    await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {routine} TO {definer}, {OPERATOR_ROLE}"))


async def bind_manifest(
    connection: AsyncConnection,
    general_database: str,
    *,
    environment_id: str,
    image_id: str,
    receipt_id: str,
    profile_document: dict,
    old_profile_document: dict,
    actor: str | None = None,
) -> dict:
    """Call the offline definer using the named operator's connection, then commit its receipt."""
    await require_mariadb(connection)
    if actor is not None:
        _require(
            actor == await connection.scalar(text("SELECT SUBSTRING_INDEX(USER(),'@',1)")),
            "native bind-manifest operator differs from the authenticated login",
        )
    _require(
        _DB_NAME.fullmatch(general_database) is not None and general_database != NATIVE_DATABASE,
        "native binding requires the exact distinct ordinary Hub database",
    )
    try:
        old, new = (
            NativeSQLProfile.model_validate(value).model_dump(mode="json")
            for value in (old_profile_document, profile_document)
        )
    except ValueError as exc:
        raise NativeStateError("native bind-manifest profile document is invalid") from exc
    try:
        result = (
            await connection.execute(
                text(f"CALL {_ROUTINE}(:general, :environment, :image, :receipt, :old, :new)"),
                {
                    "general": general_database,
                    "environment": _identity(environment_id),
                    "image": _identity(image_id),
                    "receipt": _identity(receipt_id),
                    "old": canonical_json(old).decode(),
                    "new": canonical_json(new).decode(),
                },
            )
        ).one()
        await connection.commit()
    except DBAPIError as exc:
        await connection.rollback()
        error = getattr(exc.orig, "args", ())
        if len(error) == 2 and error[0] == 1644 and error[1] in _REFUSALS:
            raise NativeGrantBindingError(error[1]) from None
        raise NativeStateError("native bind-manifest was refused or unconfirmed") from None
    return _object(result.evidence_json) | {"receipt_id": receipt_id, "receipt_digest": result.receipt_digest}
