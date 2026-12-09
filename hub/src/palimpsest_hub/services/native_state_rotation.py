"""Offline preparation rotation. The definer owns every binding transition."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from palimpsest_local.cloud_env import CloudEnvError
from palimpsest_local.native_material import private_bytes
from palimpsest_local.nova_native_cloud import (
    PACKAGE_ROTATION_SCHEMA,
    PREPARATION_EVIDENCE_SCHEMA,
    TLS_ROTATION_SCHEMA,
)
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.config import NativeSQLProfile
from palimpsest_hub.services.native_state_connection import (
    NATIVE_ADMIN,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    require_mariadb,
)
from palimpsest_hub.services.native_state_effects import ACTIVE_INSTALLATION, UUID_PATTERN
from palimpsest_hub.services.native_state_evidence import canonical_json
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER, NativeGrantBindingError
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE, OPERATOR_USER
from palimpsest_hub.services.native_state_import import _pairs

_READ = "palimpsest_native_preparation_evidence"
_ROTATE = "palimpsest_native_rotate_preparation"
_ROTATE_PACKAGE = "palimpsest_native_rotate_package"
_DEFINER = f"'{NATIVE_INNER_DEFINER}'@'%'"
_GENERATION = r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$"
_ENVIRONMENT_FIELDS = (
    "marker",
    "deployment_id",
    "project_id",
    "user_id",
    "worker_id",
    "share_id",
    "export_path",
    "legacy_path_digest",
)
_TLS_TIMES = ("ca_not_before_unix", "ca_not_after_unix", "leaf_not_before_unix", "leaf_not_after_unix")
_IDENTITY_FIELDS = {
    "schema",
    "environment_id",
    "worker_id",
    "worker_fixed_address",
    "worker_port_id",
    "previous_generation",
    "previous_preparation_digest",
    "generation",
    "credential_generation",
    "worker_tls_fingerprints",
    "installed_unix",
}
_ROTATION_FIELDS = _IDENTITY_FIELDS | {"tls_validity"}
_PACKAGE_ROTATION_FIELDS = _IDENTITY_FIELDS | {"previous_package_sha256", "package_sha256"}


def _drain_checks(environment: str, generation: str, grant: str) -> tuple[tuple[str, str], ...]:
    return (
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_operations o
             WHERE o.environment_id={environment} AND o.phase<>'settled')""",
            "operation is not settled",
        ),
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_effects x JOIN palimpsest_native_operations o ON o.id=x.operation_id
             WHERE o.environment_id={environment} AND (x.state IN ('armed','uncertain') OR x.receipt_digest IS NULL))""",
            "effect is unresolved",
        ),
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_instances i WHERE i.environment_id={environment}
             AND (i.status NOT IN ('deleted','error') OR i.server_id IS NOT NULL))""",
            "instance still owns work",
        ),
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_resources r WHERE r.environment_id={environment}
             AND r.run_id IS NOT NULL AND r.state<>'absent')""",
            "provider resource absence is not proven",
        ),
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_resume_requests r JOIN palimpsest_native_instances i
             ON i.id=r.instance_id WHERE i.environment_id={environment}
             AND (r.terminal_status IS NULL OR r.terminal_receipt_digest IS NULL))""",
            "resume intent is unresolved",
        ),
        # The terminal routines issue this exact receipt only after checking allocation and resource absence.
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_instances i WHERE i.environment_id={environment}
             AND i.preparation_generation={generation} AND NOT i.historical AND NOT EXISTS (
                 SELECT 1 FROM palimpsest_native_operations o
                 WHERE o.instance_id=i.id AND o.environment_id=i.environment_id AND o.phase='settled'
                 AND o.fence=(SELECT MAX(last.fence) FROM palimpsest_native_operations last
                     WHERE last.instance_id=i.id AND last.environment_id=i.environment_id)
                 AND o.receipt_digest=o.settlement_digest
                 AND BINARY o.receipt_digest=CONCAT('sha256:', SHA2(o.settlement_json,256))
                 AND JSON_VALUE(o.settlement_json,'$.schema')='palimpsest.native-terminal.v1'
                 AND JSON_VALUE(o.settlement_json,'$.environment')=i.environment_id
                 AND JSON_VALUE(o.settlement_json,'$.instance')=i.id
                 AND JSON_VALUE(o.settlement_json,'$.operation')=o.id
                 AND JSON_VALUE(o.settlement_json,'$.run')=i.run_id
                 AND JSON_VALUE(o.settlement_json,'$.status')=i.status
                 AND JSON_TYPE(JSON_EXTRACT(o.settlement_json,'$.server_id'))='NULL'))""",
            "terminal instance lacks provider-absence evidence",
        ),
        (
            f"""({grant} IS NOT NULL AND NOT EXISTS (
             SELECT 1 FROM palimpsest_native_grants g JOIN palimpsest_native_grant_usage u USING (environment_id,grant_id)
             WHERE g.environment_id={environment} AND g.grant_id={grant}
             AND (u.state IN ('suspended','revoked') OR g.expires_us<=v_now)))""",
            "selected grant is still open",
        ),
        (
            f"""EXISTS (SELECT 1 FROM palimpsest_native_grants g LEFT JOIN palimpsest_native_grant_usage u
             USING (environment_id,grant_id) WHERE g.environment_id={environment}
             AND JSON_CONTAINS_PATH(g.approval_json,'one','$.cleanup_of_grant_id')
             AND (u.state IS NULL OR (u.state='eligible' AND g.cleanup_expires_us>v_now)))""",
            "linked cleanup grant is still open",
        ),
    )


_READ_DRAIN = " OR ".join(condition for condition, _ in _drain_checks("e.environment_id", "p.generation", "e.grant_id"))
_WRITE_DRAIN = "\n".join(
    f"IF {condition} THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation: {message}'; END IF;"
    for condition, message in _drain_checks("v_environment", "v_previous", "v_grant")
)
_NOW_US = "CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED)"

_EVIDENCE_ROUTINE = f"""
CREATE DEFINER={_DEFINER} PROCEDURE {_READ}(IN p_env CHAR(36), IN p_generation VARCHAR(64))
SQL SECURITY DEFINER READS SQL DATA
BEGIN
    DECLARE v_actor VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(),'@',1);
    DECLARE v_installation CHAR(36);
    DECLARE v_now BIGINT UNSIGNED DEFAULT {_NOW_US};
    IF v_actor REGEXP BINARY '^{OPERATOR_USER.pattern}$' THEN
        -- Serialize the operator snapshot with other native writers before any consistent read.
        {ACTIVE_INSTALLATION} FOR UPDATE;
    ELSEIF v_actor='{NATIVE_ADMIN}' AND p_generation IS NULL THEN
        {ACTIVE_INSTALLATION};
    ELSE
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native preparation evidence requires an approved login';
    END IF;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native SQL installation is not active';
    END IF;
    SELECT e.environment_id,{",".join(f"e.{field}" for field in _ENVIRONMENT_FIELDS)},e.state,
        p.generation,p.credential_generation,p.preparation_digest,p.evidence_json,
        (e.state IN ('ready','disabled') AND e.operation_id IS NULL AND p.generation=e.preparation_generation
         AND NOT ({_READ_DRAIN})) AS drained
    FROM palimpsest_native_environments e JOIN palimpsest_native_bindings b USING (environment_id)
    JOIN palimpsest_native_preparations p ON p.environment_id=e.environment_id
        AND BINARY p.generation=BINARY COALESCE(p_generation,e.preparation_generation)
    WHERE e.environment_id=p_env;
END
"""

_SQL_ENVIRONMENT = ",".join(f"'{field}',e.{field}" for field in _ENVIRONMENT_FIELDS)
_TIME_TYPES = " OR ".join(f"NOT (JSON_TYPE(JSON_EXTRACT(v_tls,'$.{key}')) <=> 'INTEGER')" for key in _TLS_TIMES)
_TLS_CHECKS = f"""
    IF v_credentials=v_old_credentials OR EXISTS (SELECT 1 FROM palimpsest_native_preparations
         WHERE environment_id=v_environment AND (generation=v_generation OR credential_generation=v_credentials)) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation generation already exists';
    END IF;
    SET v_pins=JSON_EXTRACT(p_rotation,'$.worker_tls_fingerprints'),v_tls=JSON_EXTRACT(p_rotation,'$.tls_validity');
    IF NOT COALESCE(JSON_TYPE(v_pins)='OBJECT' AND JSON_LENGTH(v_pins)=2
         AND JSON_VALUE(v_pins,'$."ca.pem"') REGEXP BINARY '^[0-9a-f]{{64}}$'
         AND JSON_VALUE(v_pins,'$."server.pem"') REGEXP BINARY '^[0-9a-f]{{64}}$'
         AND BINARY JSON_VALUE(v_pins,'$."ca.pem"')<>JSON_VALUE(v_pins,'$."server.pem"')
         AND BINARY JSON_VALUE(v_pins,'$."ca.pem"')<>JSON_VALUE(v_old_evidence,'$.worker_tls_fingerprints."ca.pem"')
         AND BINARY JSON_VALUE(v_pins,'$."server.pem"')<>JSON_VALUE(v_old_evidence,'$.worker_tls_fingerprints."server.pem"')
         AND JSON_TYPE(v_tls)='OBJECT' AND JSON_LENGTH(v_tls)=4
         AND JSON_TYPE(JSON_EXTRACT(p_rotation,'$.installed_unix'))='INTEGER', FALSE) OR {_TIME_TYPES} THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation needs new TLS pins and exact certificate validity';
    END IF;
    SET v_installed=JSON_VALUE(p_rotation,'$.installed_unix'),v_ca_start=JSON_VALUE(v_tls,'$.ca_not_before_unix'),
        v_ca_end=JSON_VALUE(v_tls,'$.ca_not_after_unix'),v_leaf_start=JSON_VALUE(v_tls,'$.leaf_not_before_unix'),
        v_leaf_end=JSON_VALUE(v_tls,'$.leaf_not_after_unix');
    IF NOT COALESCE(v_ca_start BETWEEN 1 AND v_installed AND v_leaf_start BETWEEN 1 AND v_installed
         AND v_installed<=v_now DIV 1000000 AND v_ca_end-v_ca_start BETWEEN 1 AND 2592000
         AND v_leaf_end-v_leaf_start BETWEEN 1 AND 604800
         AND v_now DIV 1000000+172800<LEAST(v_ca_end,v_leaf_end), FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation TLS validity differs from the permitted window';
    END IF;
    IF NOT COALESCE(OCTET_LENGTH(p_evidence)<=131072 AND JSON_EQUALS(p_evidence,JSON_SET(v_old_evidence,
        '$.worker_tls_fingerprints',JSON_QUERY(v_pins,'$'),'$.tls_validity',JSON_QUERY(v_tls,'$'),
        '$.rotated_from',v_old_digest)), FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation would change immutable preparation evidence';
    END IF;"""

# A package rotation replaces only the worker palimpsest_local pins; TLS material and its generation stay.
_PACKAGE_CHECKS = """
    IF NOT (BINARY v_credentials <=> BINARY v_old_credentials) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native package rotation keeps the credential generation';
    END IF;
    IF EXISTS (SELECT 1 FROM palimpsest_native_preparations
         WHERE environment_id=v_environment AND generation=v_generation) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation generation already exists';
    END IF;
    SET v_pins=JSON_EXTRACT(p_rotation,'$.worker_tls_fingerprints'),
        v_package=JSON_VALUE(p_rotation,'$.package_sha256');
    IF NOT COALESCE(JSON_TYPE(JSON_EXTRACT(p_rotation,'$.installed_unix'))='INTEGER', FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native package rotation needs its installation time';
    END IF;
    SET v_installed=JSON_VALUE(p_rotation,'$.installed_unix');
    IF NOT COALESCE(JSON_EQUALS(v_pins,JSON_EXTRACT(v_old_evidence,'$.worker_tls_fingerprints'))
         AND JSON_TYPE(JSON_EXTRACT(p_rotation,'$.package_sha256'))='STRING'
         AND v_package REGEXP BINARY '^[0-9a-f]{64}$' AND CHAR_LENGTH(v_package)=64
         AND BINARY JSON_VALUE(p_rotation,'$.previous_package_sha256')=JSON_VALUE(v_old_evidence,'$.package_sha256')
         AND BINARY JSON_VALUE(v_old_evidence,'$.source_package_sha256')=JSON_VALUE(v_old_evidence,'$.package_sha256')
         AND BINARY v_package<>JSON_VALUE(v_old_evidence,'$.package_sha256')
         AND v_installed BETWEEN 1 AND v_now DIV 1000000, FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native package rotation needs the recorded TLS pins and a new package';
    END IF;
    IF NOT COALESCE(OCTET_LENGTH(p_evidence)<=131072 AND JSON_EQUALS(p_evidence,JSON_SET(v_old_evidence,
        '$.package_sha256',v_package,'$.source_package_sha256',v_package,'$.rotated_from',v_old_digest)), FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation would change immutable preparation evidence';
    END IF;"""


def _rotate_routine(name: str, schema: str, field_count: int, action: str, checks: str) -> str:
    return f"""
CREATE DEFINER={_DEFINER} PROCEDURE {name}(
    IN p_receipt CHAR(36), IN p_rotation LONGTEXT CHARACTER SET utf8mb4,
    IN p_profile LONGTEXT CHARACTER SET utf8mb4, IN p_old_profile LONGTEXT CHARACTER SET utf8mb4,
    IN p_environment LONGTEXT CHARACTER SET utf8mb4, IN p_evidence LONGTEXT CHARACTER SET utf8mb4
) SQL SECURITY DEFINER MODIFIES SQL DATA
operation: BEGIN
    DECLARE v_actor VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(),'@',1);
    DECLARE v_installation CHAR(36);
    DECLARE v_environment CHAR(36);
    DECLARE v_generation VARCHAR(64);
    DECLARE v_previous VARCHAR(64);
    DECLARE v_credentials VARCHAR(64);
    DECLARE v_old_credentials VARCHAR(64);
    DECLARE v_now BIGINT UNSIGNED DEFAULT {_NOW_US};
    DECLARE v_grant VARCHAR(64);
    DECLARE v_state VARCHAR(16);
    DECLARE v_operation CHAR(36);
    DECLARE v_profile CHAR(71);
    DECLARE v_new_profile CHAR(71);
    DECLARE v_manifest CHAR(71);
    DECLARE v_old_evidence LONGTEXT;
    DECLARE v_old_digest CHAR(71);
    DECLARE v_preparation CHAR(71);
    DECLARE v_environment_json LONGTEXT;
    DECLARE v_receipt CHAR(71);
    DECLARE v_receipt_evidence LONGTEXT;
    DECLARE v_rotation CHAR(71);
    DECLARE v_pins LONGTEXT;
    DECLARE v_tls LONGTEXT;
    DECLARE v_installed BIGINT;
    DECLARE v_ca_start BIGINT;
    DECLARE v_ca_end BIGINT;
    DECLARE v_leaf_start BIGINT;
    DECLARE v_leaf_end BIGINT;
    DECLARE v_package VARCHAR(255);
    IF v_actor NOT REGEXP BINARY '^{OPERATOR_USER.pattern}$'
       OR (@@autocommit AND NOT @@in_transaction)
       OR NOT COALESCE(p_receipt REGEXP BINARY '{UUID_PATTERN}', FALSE)
       OR NOT COALESCE(JSON_TYPE(p_rotation)='OBJECT' AND OCTET_LENGTH(p_rotation)<=65536
           AND JSON_LENGTH(p_rotation)={field_count} AND JSON_VALUE(p_rotation,'$.schema')='{schema}'
           AND JSON_TYPE(p_profile)='OBJECT' AND OCTET_LENGTH(p_profile)<=65536, FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native preparation rotation command or operator';
    END IF;
    SET v_environment=JSON_VALUE(p_rotation,'$.environment_id'),
        v_generation=JSON_VALUE(p_rotation,'$.generation'),v_credentials=JSON_VALUE(p_rotation,'$.credential_generation'),
        v_previous=JSON_VALUE(p_rotation,'$.previous_generation'),
        v_rotation=CONCAT('sha256:',SHA2(p_rotation,256)),v_new_profile=CONCAT('sha256:',SHA2(p_profile,256));
    IF NOT COALESCE(v_environment REGEXP BINARY '{UUID_PATTERN}'
       AND JSON_VALUE(p_rotation,'$.environment_id')=BINARY v_environment
       AND v_generation REGEXP BINARY '{_GENERATION}' AND JSON_VALUE(p_rotation,'$.generation')=BINARY v_generation
       AND v_credentials REGEXP BINARY '{_GENERATION}' AND JSON_VALUE(p_rotation,'$.credential_generation')=BINARY v_credentials
       AND v_previous REGEXP BINARY '{_GENERATION}' AND JSON_VALUE(p_rotation,'$.previous_generation')=BINARY v_previous
       AND v_previous<>v_generation, FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native rotation identity or generation';
    END IF;
    {ACTIVE_INSTALLATION} FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native SQL installation is not active';
    END IF;
    IF EXISTS (SELECT 1 FROM palimpsest_native_admin_receipts WHERE receipt_id=p_receipt FOR UPDATE) THEN
        SELECT receipt_digest INTO v_receipt FROM palimpsest_native_admin_receipts
            WHERE receipt_id=p_receipt AND installation_id=v_installation AND environment_id=v_environment
            AND BINARY actor=BINARY v_actor AND action='{action}'
            AND BINARY JSON_VALUE(evidence_json,'$.rotation_digest')=v_rotation
            AND BINARY JSON_VALUE(evidence_json,'$.profile_digest')=v_new_profile FOR UPDATE;
        IF v_receipt IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation receipt conflict';
        END IF;
        SELECT v_receipt AS receipt_digest;
        LEAVE operation;
    END IF;
    SELECT e.state,e.operation_id,e.grant_id,b.profile_digest,b.manifest_digest,p.credential_generation,
        p.preparation_digest,p.evidence_json,JSON_OBJECT({_SQL_ENVIRONMENT},'preparation_generation',v_generation)
    INTO v_state,v_operation,v_grant,v_profile,v_manifest,v_old_credentials,v_old_digest,v_old_evidence,v_environment_json
    FROM palimpsest_native_environments e JOIN palimpsest_native_bindings b USING (environment_id)
    JOIN palimpsest_native_preparations p ON p.environment_id=e.environment_id AND p.generation=e.preparation_generation
    WHERE e.environment_id=v_environment AND BINARY p.generation=BINARY v_previous FOR UPDATE;
    IF v_state IS NULL OR v_state NOT IN ('ready','disabled') OR v_operation IS NOT NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation requires the current drained environment';
    END IF;
    {_WRITE_DRAIN}
    IF NOT COALESCE(JSON_EQUALS(p_environment,v_environment_json)
        AND BINARY JSON_VALUE(p_rotation,'$.previous_preparation_digest')=v_old_digest
        AND BINARY JSON_VALUE(p_rotation,'$.worker_id')=JSON_VALUE(v_environment_json,'$.worker_id')
        AND BINARY JSON_VALUE(p_rotation,'$.worker_port_id')=JSON_VALUE(v_old_evidence,'$.worker_port_id')
        AND BINARY JSON_VALUE(p_rotation,'$.worker_fixed_address')=JSON_VALUE(v_old_evidence,'$.worker_fixed_address'), FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation worker or preparation identity differs';
    END IF;
    IF NOT COALESCE(BINARY v_profile=CONCAT('sha256:',SHA2(p_old_profile,256))
        AND JSON_EQUALS(p_profile, JSON_SET(p_old_profile,'$.preparation_generation',v_generation,
            '$.credentials_generation',v_credentials))
        AND BINARY JSON_VALUE(p_old_profile,'$.preparation_generation')=v_previous
        AND BINARY JSON_VALUE(p_old_profile,'$.credentials_generation')=v_old_credentials
        AND BINARY JSON_VALUE(p_profile,'$.environment_id')=v_environment
        AND BINARY JSON_VALUE(p_profile,'$.project_id')=JSON_VALUE(v_environment_json,'$.project_id')
        AND BINARY JSON_VALUE(p_profile,'$.user_id')=JSON_VALUE(v_environment_json,'$.user_id')
        AND BINARY JSON_VALUE(p_profile,'$.share_id')=JSON_VALUE(v_environment_json,'$.share_id')
        AND BINARY JSON_VALUE(p_profile,'$.export')=JSON_VALUE(v_environment_json,'$.export_path')
        AND (BINARY JSON_VALUE(p_profile,'$.manifest_digest') <=> v_manifest), FALSE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native rotation profile differs outside its two generation fields';
    END IF;
    {checks}
    -- Inputs preserve the canonical encoding used by enrollment. Compare their values before hashing.
    SET v_preparation=CONCAT('sha256:',SHA2(CONCAT('{{"credential_generation":',JSON_QUOTE(v_credentials),
        ',"environment":',p_environment,',"preparation":',p_evidence,'}}'),256));
    SET v_receipt_evidence=JSON_OBJECT('rotation_digest',v_rotation,'rotation',JSON_QUERY(p_rotation,'$'),
        'profile_digest',v_new_profile,'previous_profile_digest',v_profile,'preparation_digest',v_preparation,
        'previous_preparation_digest',v_old_digest);
    SET v_receipt=CONCAT('sha256:',SHA2(CONCAT(v_installation,v_environment,p_receipt,v_actor,v_receipt_evidence),256));
    INSERT INTO palimpsest_native_preparations
        (environment_id,generation,credential_generation,preparation_digest,predecessor_digest,evidence_json,created_us)
        VALUES (v_environment,v_generation,v_credentials,v_preparation,v_old_digest,p_evidence,v_now);
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us)
        VALUES (p_receipt,v_installation,v_environment,v_actor,'{action}',v_receipt,v_receipt_evidence,v_now);
    UPDATE palimpsest_native_instances SET historical=TRUE
        WHERE environment_id=v_environment AND preparation_generation=v_previous AND NOT historical;
    UPDATE palimpsest_native_environments SET preparation_generation=v_generation,grant_id=NULL,revision=revision+1
        WHERE environment_id=v_environment;
    UPDATE palimpsest_native_bindings SET profile_digest=v_new_profile,receipt_digest=v_receipt,revision=revision+1
        WHERE environment_id=v_environment;
    SELECT v_receipt AS receipt_digest;
END
"""


_ROTATE_ROUTINE = _rotate_routine(
    _ROTATE, TLS_ROTATION_SCHEMA, len(_ROTATION_FIELDS), "rotate-preparation", _TLS_CHECKS
)
_ROTATE_PACKAGE_ROUTINE = _rotate_routine(
    _ROTATE_PACKAGE, PACKAGE_ROTATION_SCHEMA, len(_PACKAGE_ROTATION_FIELDS), "rotate-package", _PACKAGE_CHECKS
)


async def install_rotation_routines(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("preparation rotation requires the dedicated native database")
    for suffix, privileges in {
        "state_schema": "SELECT (singleton, installation_id, schema_version, writer_protocol, custody_mode, activation_receipt)",
        "environments": f"SELECT (environment_id, {', '.join(_ENVIRONMENT_FIELDS)}, preparation_generation, grant_id, "
        "operation_id, state, revision), UPDATE (preparation_generation, grant_id, revision)",
        "bindings": "SELECT (environment_id, profile_digest, manifest_digest, revision), UPDATE (profile_digest, receipt_digest, revision)",
        "preparations": "SELECT, INSERT",
        "grants": "SELECT (environment_id, grant_id, approval_json, expires_us, cleanup_expires_us)",
        "grant_usage": "SELECT (environment_id, grant_id, state)",
        "instances": "SELECT (id, environment_id, preparation_generation, run_id, status, server_id, historical), UPDATE (historical)",
        "resources": "SELECT (environment_id, run_id, state)",
        "operations": "SELECT (id, environment_id, instance_id, fence, phase, receipt_digest, settlement_digest, settlement_json)",
        "effects": "SELECT (operation_id, state, receipt_digest)",
        "resume_requests": "SELECT (instance_id, terminal_status, terminal_receipt_digest)",
        "admin_receipts": "SELECT (receipt_id, installation_id, environment_id, actor, action, receipt_digest, evidence_json), INSERT",
    }.items():
        await ddl.execute(text(f"GRANT {privileges} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {_DEFINER}"))
    await ddl.execute(text(f"CREATE ROLE IF NOT EXISTS {OPERATOR_ROLE}"))
    for name, body, principals in (
        (_READ, _EVIDENCE_ROUTINE, f"'{NATIVE_ADMIN}'@'%', {OPERATOR_ROLE}"),
        (_ROTATE, _ROTATE_ROUTINE, OPERATOR_ROLE),
        (_ROTATE_PACKAGE, _ROTATE_PACKAGE_ROUTINE, OPERATOR_ROLE),
    ):
        await ddl.execute(text(f"DROP PROCEDURE IF EXISTS {name}"))
        await ddl.execute(text(body))
        await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.{name} TO {_DEFINER}, {principals}"))


async def upgrade_rotation_routines(ddl: AsyncConnection) -> dict:
    """Reinstall rotation routines on an active bound ledger; no table or row changes."""
    await require_mariadb(ddl)
    if not await ddl.scalar(
        text(
            "SELECT 1 FROM palimpsest_native_state_schema s JOIN palimpsest_native_admin_receipts r "
            "ON r.installation_id=s.installation_id AND r.receipt_digest=s.activation_receipt AND r.action='activate' "
            "WHERE s.singleton=1 AND s.custody_mode='sql_active' "
            "AND s.schema_version=:version AND s.writer_protocol=:version AND EXISTS (SELECT 1 FROM "
            "information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME='palimpsest_native_bindings')"
        ),
        {"version": NATIVE_SCHEMA_VERSION},
    ) or not await ddl.scalar(text("SELECT 1 FROM palimpsest_native_bindings LIMIT 1")):
        raise NativeStateError("rotation routine upgrade requires an active native SQL ledger with its binding")
    await install_rotation_routines(ddl)
    return {"routines": [_READ, _ROTATE, _ROTATE_PACKAGE]}


async def _snapshot(connection: AsyncConnection, environment_id: str, generation: str | None = None) -> dict:
    row = (
        (
            await connection.execute(
                text(f"CALL {_READ}(:environment, :generation)"),
                {
                    "environment": environment_id,
                    "generation": generation,
                },
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise NativeStateError("native preparation evidence is unavailable")
    return {
        "schema": PREPARATION_EVIDENCE_SCHEMA,
        **{
            key: row[key]
            for key in (
                *_ENVIRONMENT_FIELDS,
                "environment_id",
                "state",
                "generation",
                "credential_generation",
                "preparation_digest",
            )
        },
        "preparation": json.loads(row["evidence_json"], object_pairs_hook=_pairs),
        "drained": bool(row["drained"]),
    }


async def preparation_evidence(engine: AsyncEngine, environment_id: str) -> dict:
    """Export the current nonsecret preparation pins without touching standalone custody."""
    if re.fullmatch(UUID_PATTERN, environment_id) is None:
        raise NativeStateError("invalid native environment ID")
    try:
        async with engine.connect() as connection:
            await require_mariadb(connection)
            return await _snapshot(connection, environment_id)
    except (DBAPIError, ValueError):
        raise NativeStateError("native preparation evidence is unavailable") from None


async def rotate_preparation(
    connection: AsyncConnection,
    *,
    rotation_path: Path,
    expected_digest: str,
    receipt_id: str,
    new_profile_path: Path,
) -> dict:
    """Call inside a dedicated transaction after the caller proves the maintenance barrier."""
    await require_mariadb(connection)
    if not connection.in_transaction():
        raise NativeStateError("native preparation rotation requires an explicit transaction")
    try:
        raw = private_bytes(rotation_path)
        if expected_digest != "sha256:" + hashlib.sha256(raw).hexdigest():
            raise NativeStateError("native rotation evidence differs from the reviewed digest")
        rotation = json.loads(raw, object_pairs_hook=_pairs)
        profile = NativeSQLProfile.model_validate(json.loads(private_bytes(new_profile_path), object_pairs_hook=_pairs))
        package = rotation.get("schema") == PACKAGE_ROTATION_SCHEMA
        if (
            rotation.keys() != (_PACKAGE_ROTATION_FIELDS if package else _ROTATION_FIELDS)
            or (not package and rotation["schema"] != TLS_ROTATION_SCHEMA)
            or not re.fullmatch(UUID_PATTERN, receipt_id)
            or not re.fullmatch(UUID_PATTERN, rotation["environment_id"])
            or not re.fullmatch(_GENERATION, rotation["previous_generation"])
            or profile.preparation_generation != rotation["generation"]
            or profile.credentials_generation != rotation["credential_generation"]
            or (
                package
                and not all(
                    isinstance(rotation[key], str) and re.fullmatch(r"[0-9a-f]{64}", rotation[key])
                    for key in ("package_sha256", "previous_package_sha256")
                )
            )
        ):
            raise ValueError
    except (OSError, ValueError, AttributeError, TypeError, RecursionError, CloudEnvError):
        raise NativeStateError("invalid private native rotation evidence or profile") from None
    try:
        snapshot = await _snapshot(connection, rotation["environment_id"], rotation["previous_generation"])
        new_profile = profile.model_dump(mode="json")
        old_profile = new_profile | {
            "preparation_generation": snapshot["generation"],
            "credentials_generation": snapshot["credential_generation"],
        }
        environment = {key: snapshot[key] for key in _ENVIRONMENT_FIELDS} | {
            "preparation_generation": profile.preparation_generation,
        }
        changes = (
            {"package_sha256": rotation["package_sha256"], "source_package_sha256": rotation["package_sha256"]}
            if package
            else {
                "worker_tls_fingerprints": rotation["worker_tls_fingerprints"],
                "tls_validity": rotation["tls_validity"],
            }
        )
        evidence = snapshot["preparation"] | changes | {"rotated_from": snapshot["preparation_digest"]}
        routine = _ROTATE_PACKAGE if package else _ROTATE
        receipt = (
            await connection.execute(
                text(f"CALL {routine}(:receipt, :rotation, :profile, :old_profile, :environment, :evidence)"),
                {
                    "receipt": receipt_id,
                    "rotation": raw.decode("utf-8"),
                    "profile": canonical_json(new_profile).decode(),
                    "old_profile": canonical_json(old_profile).decode(),
                    "environment": canonical_json(environment).decode(),
                    "evidence": canonical_json(evidence).decode(),
                },
            )
        ).scalar_one()
    except DBAPIError as error:
        if error.orig.args[:1] == (1644,):
            raise NativeGrantBindingError(error.orig.args[1]) from None
        raise NativeStateError("native preparation rotation did not return a usable acknowledgement; HOLD") from None
    return {"receipt_digest": receipt}
