"""Fixed MariaDB routines for immutable native approvals and their operator gates."""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_ADMIN,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_recovery import (
    RECOVERY_SNAPSHOT,
    install_recovery_routines,
    recovery_floor_sql,
)

NATIVE_INNER_DEFINER = "palimpsest_native_inner_definer"
SQL_GRANT_SCHEMA = "palimpsest.nova-native-sql-grant.v1"

_LIMITS = ("access_rules", "cpu_servers", "gpu_servers", "images", "ports", "volumes")
_GRANT_FIELDS = (
    "schema",
    "environment",
    "grant_id",
    "project_id",
    "user_id",
    "preparation_generation",
    "expires_unix",
    "cleanup_expires_unix",
    "limits",
    "actions",
    "max_seconds",
    "boot_gib",
    "max_gpu_seconds",
    "flavors",
    "source_digest",
    "source_package_sha256",
    "probe_source_sha256",
    "allow_path_scoped_ceph",
    "allow_retained",
    "cleanup_reserve_seconds",
)
_REQUIRED_PATHS = ", ".join(f"'$.{name}'" for name in _GRANT_FIELDS)
_LIMIT_CHECKS = "\n           OR ".join(
    f"NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.limits.{name}')) <=> 'INTEGER') "
    f"OR JSON_VALUE(p_approval, '$.limits.{name}') NOT BETWEEN 0 AND 1000000"
    for name in _LIMITS
)

_LINK_SCOPE = "\n           OR ".join(
    f"NOT (BINARY JSON_VALUE(p_approval, '$.{name}') <=> BINARY JSON_VALUE(v_original, '$.{name}'))"
    for name in (
        "environment",
        "project_id",
        "user_id",
        "source_digest",
        "source_project_id",
        "source_package_sha256",
        "probe_source_sha256",
        "flavors.cpu",
        "flavors.gpu",
        "boot_gib",
    )
)
_ZERO_LIMITS = " OR ".join(f"JSON_VALUE(p_approval, '$.limits.{name}') <> 0" for name in _LIMITS)


_NO_BINDING = "native environment binding is missing"
_PROJECT_GRANT = "native manifest binding refuses source_project_id grants"
_NO_VALIDITY = "native preparation lacks certificate validity evidence"
_LEAF_LIMIT = "native grant outlives worker leaf certificate"
_CA_LIMIT = "native grant outlives worker CA certificate"
_BINDING_REFUSALS = {_NO_BINDING, _PROJECT_GRANT, _NO_VALIDITY, _LEAF_LIMIT, _CA_LIMIT}

_CHECK_BINDING_WINDOW = f"""
    IF v_custody='sql_active' AND v_binding IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_NO_BINDING}';
    END IF;
    IF v_manifest IS NOT NULL AND JSON_CONTAINS_PATH(v_document,'one','$.source_project_id') THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_PROJECT_GRANT}';
    END IF;
    IF NOT COALESCE(JSON_EQUALS(JSON_EXTRACT(v_document,'$.actions'),JSON_ARRAY('cleanup'))
       AND JSON_VALUE(v_document,'$.cleanup_of_grant_id') IS NOT NULL,FALSE) THEN
        SET v_tls=NULL;
        SELECT JSON_EXTRACT(evidence_json,'$.tls_validity') INTO v_tls FROM palimpsest_native_preparations
            WHERE environment_id=p_environment AND generation=JSON_VALUE(v_document,'$.preparation_generation');
        IF NOT (JSON_TYPE(JSON_EXTRACT(v_tls,'$.leaf_not_after_unix')) <=> 'INTEGER')
           OR NOT (JSON_TYPE(JSON_EXTRACT(v_tls,'$.ca_not_after_unix')) <=> 'INTEGER')
           OR NOT (JSON_TYPE(JSON_EXTRACT(v_tls,'$.leaf_not_before_unix')) <=> 'INTEGER')
           OR NOT (JSON_TYPE(JSON_EXTRACT(v_tls,'$.ca_not_before_unix')) <=> 'INTEGER') THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_NO_VALIDITY}';
        END IF;
        SET v_leaf=JSON_VALUE(v_tls,'$.leaf_not_after_unix'), v_ca=JSON_VALUE(v_tls,'$.ca_not_after_unix');
        SET v_floor_unix=GREATEST(CAST(JSON_VALUE(v_document,'$.expires_unix') AS DECIMAL(30,0)) + 172800,
                                  CAST(JSON_VALUE(v_document,'$.cleanup_expires_unix') AS DECIMAL(30,0)));
        IF v_floor_unix IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant window is invalid';
        ELSEIF v_floor_unix >= LEAST(v_leaf,v_ca) THEN
            IF v_leaf<=v_ca THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_LEAF_LIMIT}';
            ELSE
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = '{_CA_LIMIT}';
            END IF;
        END IF;
    END IF;
"""


class NativeGrantBindingError(NativeStateError):
    """An explicit grant binding or certificate refusal safe to show to the operator."""


# The authenticated login, not a caller-supplied actor parameter, owns the receipt.
_GRANT_ROUTINE = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_manage_grant(
    IN p_action VARCHAR(16), IN p_environment CHAR(36), IN p_grant VARCHAR(64),
    IN p_approval LONGTEXT CHARACTER SET utf8mb4, IN p_digest CHAR(71), IN p_receipt CHAR(36)
) SQL SECURITY DEFINER MODIFIES SQL DATA
operation: BEGIN
    DECLARE v_installation CHAR(36);
    DECLARE v_custody VARCHAR(16);
    DECLARE v_binding CHAR(36);
    DECLARE v_manifest CHAR(71);
    DECLARE v_tls LONGTEXT;
    DECLARE v_leaf DECIMAL(30,0);
    DECLARE v_ca DECIMAL(30,0);
    DECLARE v_floor_unix DECIMAL(30,0);
    DECLARE v_project CHAR(32);
    DECLARE v_user CHAR(32);
    DECLARE v_generation VARCHAR(64);
    DECLARE v_package CHAR(64);
    DECLARE v_probe CHAR(64);
    DECLARE v_state VARCHAR(16);
    DECLARE v_environment_state VARCHAR(16);
    DECLARE v_operation CHAR(36);
    DECLARE v_previous CHAR(71);
    DECLARE v_evidence LONGTEXT;
    DECLARE v_receipt CHAR(71);
    DECLARE v_expiry BIGINT UNSIGNED;
    DECLARE v_cleanup BIGINT UNSIGNED;
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6)) * 1000000 AS UNSIGNED);
    DECLARE v_link VARCHAR(64);
    DECLARE v_original LONGTEXT;
    DECLARE v_document LONGTEXT;
    DECLARE v_proof LONGTEXT;
    DECLARE v_floor LONGTEXT DEFAULT '{{}}';
    DECLARE v_has_recovery BOOLEAN DEFAULT FALSE;
    IF p_action IS NULL OR p_action NOT IN ('register', 'select', 'suspend', 'revoke')
       OR p_grant IS NULL OR p_grant NOT REGEXP BINARY '^[a-z0-9][a-z0-9-]{{0,63}}$'
       OR p_environment IS NULL OR p_environment NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
       OR p_receipt IS NULL OR p_receipt NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$' THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'invalid native grant command';
    END IF;
    SELECT installation_id, custody_mode INTO v_installation, v_custody FROM palimpsest_native_state_schema
        WHERE singleton = 1 AND schema_version = {NATIVE_SCHEMA_VERSION} AND writer_protocol = {NATIVE_SCHEMA_VERSION}
        FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native installation epoch mismatch';
    END IF;
    SELECT project_id, user_id, preparation_generation, state, operation_id
        INTO v_project, v_user, v_generation, v_environment_state, v_operation
        FROM palimpsest_native_environments WHERE environment_id = p_environment FOR UPDATE;
    IF v_project IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native environment unavailable';
    END IF;
    SELECT environment_id, manifest_digest INTO v_binding, v_manifest FROM palimpsest_native_bindings
        WHERE environment_id=p_environment;
    SELECT digest INTO v_previous FROM palimpsest_native_grants
        WHERE environment_id = p_environment AND grant_id = p_grant;
    IF p_action = 'register' THEN
        IF p_approval IS NULL OR OCTET_LENGTH(p_approval) > 32768 OR NOT JSON_VALID(p_approval)
           OR p_digest IS NULL OR BINARY p_digest <> CONCAT('sha256:', SHA2(p_approval, 256)) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant digest mismatch';
        END IF;
        IF v_previous IS NOT NULL THEN
            IF BINARY v_previous <> p_digest THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant ID is bound to another immutable approval';
            END IF;
            SET v_document=p_approval;
            {_CHECK_BINDING_WINDOW}
            IF NOT EXISTS (SELECT 1 FROM palimpsest_native_grant_events
                WHERE environment_id=p_environment AND grant_id=p_grant AND action='registered') THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant registration receipt missing';
            END IF;
            SELECT receipt_digest FROM palimpsest_native_grant_events
                WHERE environment_id=p_environment AND grant_id=p_grant AND action='registered';
            LEAVE operation;
        END IF;
        SET v_has_recovery=JSON_CONTAINS_PATH(p_approval,'one','$.recovery');
        IF JSON_CONTAINS_PATH(p_approval,'one','$.cleanup_of_grant_id') THEN
            IF v_has_recovery OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval,'$.cleanup_of_grant_id')) <=> 'STRING')
               OR NOT COALESCE(JSON_VALUE(p_approval,'$.cleanup_of_grant_id') REGEXP BINARY
                   '^[a-z0-9][a-z0-9-]{{0,63}}$',FALSE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'invalid linked native cleanup grant';
            END IF;
            SET v_link=JSON_VALUE(p_approval,'$.cleanup_of_grant_id');
            SELECT approval_json INTO v_original FROM palimpsest_native_grants
                WHERE environment_id=p_environment AND grant_id=v_link AND grant_id<>p_grant
                    AND JSON_VALUE(approval_json,'$.schema')='{SQL_GRANT_SCHEMA}'
                    AND JSON_CONTAINS(JSON_EXTRACT(approval_json,'$.actions'), '\"run\"')
                    AND NOT JSON_CONTAINS_PATH(approval_json,'one','$.cleanup_of_grant_id');
            IF v_original IS NULL OR {_LINK_SCOPE}
               OR NOT (JSON_EXTRACT(p_approval,'$.allow_retained') <=> 'false')
               OR JSON_VALUE(p_approval,'$.max_gpu_seconds')<>0
               OR JSON_VALUE(p_approval,'$.cleanup_reserve_seconds')<>0 OR {_ZERO_LIMITS} THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'linked native cleanup scope or limits differ';
            END IF;
            SET v_generation=JSON_VALUE(v_original,'$.preparation_generation');
        END IF;
        SELECT JSON_VALUE(evidence_json, '$.source_package_sha256'), JSON_VALUE(evidence_json, '$.probe_source_sha256')
            INTO v_package, v_probe FROM palimpsest_native_preparations
            WHERE environment_id=p_environment AND generation=v_generation;
        IF JSON_TYPE(p_approval) <> 'OBJECT'
           OR NOT (JSON_VALUE(p_approval, '$.schema') <=> '{SQL_GRANT_SCHEMA}')
           OR NOT (JSON_VALUE(p_approval, '$.environment') <=> p_environment)
           OR NOT (JSON_VALUE(p_approval, '$.grant_id') <=> p_grant)
           OR NOT (JSON_VALUE(p_approval, '$.project_id') <=> v_project)
           OR NOT (JSON_VALUE(p_approval, '$.user_id') <=> v_user)
           OR NOT (JSON_VALUE(p_approval, '$.preparation_generation') <=> v_generation)
           OR JSON_LENGTH(p_approval) <> {len(_GRANT_FIELDS)}
                + JSON_CONTAINS_PATH(p_approval,'one','$.source_project_id') + (v_link IS NOT NULL) + v_has_recovery
           OR NOT JSON_CONTAINS_PATH(p_approval, 'all', {_REQUIRED_PATHS})
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.max_seconds')) <=> 'INTEGER')
           OR JSON_VALUE(p_approval, '$.max_seconds') NOT BETWEEN 1 AND 3600
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.cleanup_reserve_seconds')) <=> 'INTEGER')
           OR JSON_VALUE(p_approval, '$.cleanup_reserve_seconds') < 0
           OR CAST(JSON_VALUE(p_approval, '$.cleanup_reserve_seconds') AS SIGNED)
              >= CAST(JSON_VALUE(p_approval, '$.max_seconds') AS SIGNED)
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.boot_gib')) <=> 'INTEGER')
           OR JSON_VALUE(p_approval, '$.boot_gib') NOT BETWEEN 4 AND 80
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.max_gpu_seconds')) <=> 'INTEGER')
           OR JSON_VALUE(p_approval, '$.max_gpu_seconds') NOT BETWEEN 0 AND 31536000
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.allow_retained')) <=> 'BOOLEAN')
           OR NOT (JSON_EXTRACT(p_approval, '$.allow_path_scoped_ceph') <=> 'true')
           OR NOT COALESCE(v_package REGEXP BINARY '^[0-9a-f]{{64}}$', FALSE)
           OR NOT (JSON_VALUE(p_approval, '$.source_package_sha256') <=> v_package)
           OR NOT COALESCE(v_probe REGEXP BINARY '^[0-9a-f]{{64}}$', FALSE)
           OR NOT (JSON_VALUE(p_approval, '$.probe_source_sha256') <=> v_probe)
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.flavors')) <=> 'OBJECT')
           OR JSON_LENGTH(JSON_EXTRACT(p_approval, '$.flavors')) <> 2
           OR NOT COALESCE(JSON_VALUE(p_approval, '$.flavors.cpu') REGEXP BINARY
                 '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$', FALSE)
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.flavors.gpu')) <=> 'NULL'
                 OR COALESCE(JSON_VALUE(p_approval, '$.flavors.gpu') REGEXP BINARY
                 '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$', FALSE))
           OR IF(JSON_CONTAINS_PATH(p_approval, 'one', '$.source_project_id'),
                 NOT (JSON_VALUE(p_approval, '$.source_project_id') <=> v_project)
                 OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.source_digest')) <=> 'NULL')
                 OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.flavors.gpu')) <=> 'NULL')
                 OR JSON_VALUE(p_approval, '$.limits.gpu_servers') <> 0 OR JSON_VALUE(p_approval, '$.max_gpu_seconds') <> 0,
                 NOT COALESCE(JSON_VALUE(p_approval, '$.source_digest') REGEXP BINARY '^sha256:[0-9a-f]{{64}}$', FALSE))
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.expires_unix')) <=> 'INTEGER')
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.cleanup_expires_unix')) <=> 'INTEGER')
           OR JSON_VALUE(p_approval,'$.expires_unix') NOT BETWEEN 1 AND 253402300799
           OR JSON_VALUE(p_approval,'$.cleanup_expires_unix') NOT BETWEEN 1 AND 253402300799
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.limits')) <=> 'OBJECT')
           OR JSON_LENGTH(JSON_EXTRACT(p_approval, '$.limits')) <> {len(_LIMITS)}
           OR {_LIMIT_CHECKS}
           OR NOT (JSON_TYPE(JSON_EXTRACT(p_approval, '$.actions')) <=> 'ARRAY')
           OR IF(v_link IS NULL, JSON_LENGTH(JSON_EXTRACT(p_approval,'$.actions'))<>2
               OR NOT JSON_CONTAINS(JSON_EXTRACT(p_approval,'$.actions'), JSON_ARRAY('run','cleanup')),
               NOT JSON_EQUALS(JSON_EXTRACT(p_approval,'$.actions'), JSON_ARRAY('cleanup'))) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant document or authorization mismatch';
        END IF;
        IF v_link IS NULL THEN
            CALL {RECOVERY_SNAPSHOT}(p_environment,v_generation,v_proof);
            IF v_proof IS NULL OR NOT COALESCE(
                IF(v_has_recovery, JSON_LENGTH(JSON_EXTRACT(v_proof,'$.runs'))>0
                    AND JSON_EQUALS(JSON_EXTRACT(p_approval,'$.recovery'),v_proof),
                    JSON_LENGTH(JSON_EXTRACT(v_proof,'$.runs'))=0),FALSE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native recovery approval is incomplete or stale';
            END IF;
            IF v_has_recovery THEN
                SET v_floor={recovery_floor_sql("p_environment")};
            END IF;
        END IF;
        SET v_expiry = CAST(JSON_VALUE(p_approval, '$.expires_unix') AS UNSIGNED) * 1000000;
        SET v_cleanup = CAST(JSON_VALUE(p_approval, '$.cleanup_expires_unix') AS UNSIGNED) * 1000000;
        IF v_cleanup <= v_now OR (v_link IS NULL AND v_expiry <= v_now)
           OR v_cleanup <= v_expiry OR v_cleanup - v_expiry > 3600000000
           OR (v_link IS NOT NULL AND v_expiry > v_now) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant window is invalid';
        END IF;
        SET v_document=p_approval;
        {_CHECK_BINDING_WINDOW}
        INSERT INTO palimpsest_native_grants (environment_id, grant_id, digest, approval_json, expires_us, cleanup_expires_us)
            VALUES (p_environment, p_grant, p_digest, p_approval, v_expiry, v_cleanup);
        INSERT INTO palimpsest_native_grant_usage (environment_id, grant_id, state, usage_json)
            VALUES (p_environment, p_grant, 'eligible', v_floor);
        SET v_state = 'eligible';
    ELSE
        IF p_approval IS NOT NULL OR p_digest IS NOT NULL OR v_previous IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'unknown native grant or incompatible input';
        END IF;
        SELECT state INTO v_state FROM palimpsest_native_grant_usage
            WHERE environment_id = p_environment AND grant_id = p_grant FOR UPDATE;
        IF v_state IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant usage gate is missing';
        END IF;
        IF p_action = 'select' THEN
            IF v_operation IS NOT NULL OR v_environment_state NOT IN ('ready', 'disabled') OR v_state <> 'eligible'
               OR EXISTS (SELECT 1 FROM palimpsest_native_instances i WHERE i.environment_id = p_environment
                         AND NOT i.historical AND i.status NOT IN ('deleted','error')) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant selection requires a drained environment';
            END IF;
            SELECT approval_json INTO v_document FROM palimpsest_native_grants WHERE environment_id=p_environment
                AND grant_id=p_grant AND expires_us>v_now AND JSON_VALUE(approval_json,'$.preparation_generation')=v_generation
                AND NOT JSON_CONTAINS_PATH(approval_json,'one','$.cleanup_of_grant_id');
            IF v_document IS NULL THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant approval is stale or cleanup-only';
            END IF;
            {_CHECK_BINDING_WINDOW}
            CALL {RECOVERY_SNAPSHOT}(p_environment,v_generation,v_proof);
            SET v_has_recovery=JSON_CONTAINS_PATH(v_document,'one','$.recovery');
            IF v_proof IS NULL OR NOT COALESCE(
                IF(v_has_recovery, JSON_LENGTH(JSON_EXTRACT(v_proof,'$.runs'))>0
                    AND JSON_EQUALS(JSON_EXTRACT(v_document,'$.recovery'),v_proof),
                    JSON_LENGTH(JSON_EXTRACT(v_proof,'$.runs'))=0),FALSE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native recovery approval is incomplete or stale';
            END IF;
            IF v_has_recovery THEN
                UPDATE palimpsest_native_grant_usage SET usage_json={recovery_floor_sql("p_environment")}
                    WHERE environment_id=p_environment AND grant_id=p_grant;
            END IF;
            UPDATE palimpsest_native_environments SET grant_id = p_grant WHERE environment_id = p_environment;
        ELSEIF v_state = 'revoked' OR v_state = 'historical' THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native grant cannot change state';
        END IF;
    END IF;
    UPDATE palimpsest_native_state_schema SET revision = revision + 1 WHERE singleton = 1;
    UPDATE palimpsest_native_environments SET revision = revision + 1 WHERE environment_id = p_environment;
    UPDATE palimpsest_native_grant_usage SET revision = revision + 1,
        state = CASE p_action WHEN 'suspend' THEN 'suspended' WHEN 'revoke' THEN 'revoked' ELSE state END
        WHERE environment_id = p_environment AND grant_id = p_grant;
    SET v_evidence = JSON_OBJECT('grant_id', p_grant, 'old_state', v_state, 'approval', COALESCE(p_digest, v_previous));
    SET v_receipt = CONCAT('sha256:', SHA2(CONCAT(v_installation, p_environment, p_receipt, p_action, USER(), v_evidence), 256));
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id, installation_id, environment_id, actor, action, receipt_digest, evidence_json, created_us)
        VALUES (p_receipt, v_installation, p_environment, SUBSTRING_INDEX(USER(), '@', 1), CONCAT('grant-', p_action),
                v_receipt, v_evidence, v_now);
    INSERT INTO palimpsest_native_grant_events (environment_id, grant_id, action, actor, receipt_digest, created_us)
        VALUES (p_environment, p_grant,
                CASE p_action WHEN 'register' THEN 'registered' WHEN 'select' THEN 'selected'
                              WHEN 'suspend' THEN 'suspended' ELSE 'revoked' END,
                SUBSTRING_INDEX(USER(), '@', 1), v_receipt, v_now);
    SELECT v_receipt AS receipt_digest;
END
"""


async def install_grant_routine(ddl: AsyncConnection, *, install_recovery: bool = True) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("grant routines require the dedicated native database")
    target = f"'{NATIVE_INNER_DEFINER}'@'%'"
    permissions = {
        "state_schema": "SELECT (singleton, installation_id, schema_version, writer_protocol, revision, custody_mode), UPDATE (revision)",
        "environments": "SELECT (environment_id, project_id, user_id, preparation_generation, state, operation_id, grant_id, revision), UPDATE (grant_id, revision)",
        "bindings": "SELECT (environment_id, manifest_digest)",
        "instances": "SELECT (environment_id, status, historical)",
        "preparations": "SELECT (environment_id, generation, evidence_json)",
        "grants": "SELECT (environment_id, grant_id, digest, approval_json, expires_us), INSERT",
        "grant_usage": "SELECT (environment_id, grant_id, state, revision, usage_json), INSERT, "
        "UPDATE (revision, state, usage_json)",
        "grant_events": "SELECT (environment_id, grant_id, action, receipt_digest), INSERT",
        "admin_receipts": "INSERT",
    }
    for suffix, privilege in permissions.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {target}"))
    if install_recovery:
        await install_recovery_routines(ddl, target)
    routine = f"{NATIVE_DATABASE}.palimpsest_native_manage_grant"
    await ddl.execute(text(f"DROP PROCEDURE IF EXISTS {routine}"))
    await ddl.execute(text(_GRANT_ROUTINE))
    for principal in (target, f"'{NATIVE_ADMIN}'@'%'"):
        await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {routine} TO {principal}"))


async def grant_command(
    engine: AsyncEngine, action: str, environment_id: str, grant_id: str, receipt_id: str, approval: dict | None = None
) -> str:
    async def execute(connection: AsyncConnection) -> str:
        try:
            result = await connection.execute(
                text("CALL palimpsest_native_manage_grant(:action, :env, :grant, :approval, :digest, :receipt)"),
                {
                    "action": action,
                    "env": environment_id,
                    "grant": grant_id,
                    "approval": None if approval is None else canonical_json(approval).decode(),
                    "digest": None if approval is None else digest(approval),
                    "receipt": receipt_id,
                },
            )
        except DBAPIError as exc:
            error = exc.orig.args
            if len(error) == 2 and error[0] == 1644 and error[1] in _BINDING_REFUSALS:
                raise NativeGrantBindingError(error[1]) from None
            raise
        return result.scalar_one()

    return await acknowledged_transaction(engine, execute)
