"""Audited release for a proven predispatch HOLD; armed effects remain fenced."""

from __future__ import annotations

import re

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER

OPERATOR_ROLE = "palimpsest_native_operator"
OPERATOR_USER = re.compile(r"palimpsest_native_op_[a-z0-9][a-z0-9_-]{0,40}", re.ASCII)

_RELEASE = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_release_no_call_hold(
    IN p_env CHAR(36), IN p_op CHAR(36), IN p_fence BIGINT UNSIGNED,
    IN p_receipt CHAR(36), IN p_termination CHAR(71), IN p_review CHAR(71)
) SQL SECURITY DEFINER MODIFIES SQL DATA
release_hold: BEGIN
    DECLARE v_actor VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(), '@', 1);
    DECLARE v_installation CHAR(36);
    DECLARE v_instance CHAR(36);
    DECLARE v_grant VARCHAR(64);
    DECLARE v_digest CHAR(71);
    DECLARE v_old_actor VARCHAR(128);
    DECLARE v_old_evidence LONGTEXT;
    DECLARE v_evidence LONGTEXT;
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
    IF v_actor NOT REGEXP BINARY '^{OPERATOR_USER.pattern}$'
       OR p_env IS NULL OR p_env NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
       OR p_op IS NULL OR p_op NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
       OR p_receipt IS NULL OR p_receipt NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
       OR p_fence IS NULL OR p_fence=0
       OR p_termination IS NULL OR p_termination NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$'
       OR p_review IS NULL OR p_review NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$' THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD release identity or evidence invalid';
    END IF;
    SELECT installation_id INTO v_installation FROM palimpsest_native_state_schema
        WHERE singleton=1 AND schema_version={NATIVE_SCHEMA_VERSION} AND writer_protocol={NATIVE_SCHEMA_VERSION}
            AND custody_mode='sql_active' FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD authority unavailable';
    END IF;
    SET v_evidence=JSON_OBJECT('operation',p_op,'fence',p_fence,'before','held','after','deleted',
        'conclusion','no-dispatch','process_termination',p_termination,'review_evidence',p_review,
        'minimum_retention_days',90);
    SELECT actor,evidence_json,receipt_digest INTO v_old_actor,v_old_evidence,v_digest
        FROM palimpsest_native_admin_receipts WHERE receipt_id=p_receipt AND installation_id=v_installation
            AND environment_id=p_env AND action='release-no-call-hold';
    IF v_digest IS NOT NULL THEN
        IF BINARY v_old_actor<>v_actor OR BINARY v_old_evidence<>v_evidence THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD receipt is bound to another review';
        END IF;
        SELECT v_digest AS receipt_digest;
        LEAVE release_hold;
    END IF;
    UPDATE palimpsest_native_environments SET revision=revision+1
        WHERE environment_id=p_env AND operation_id=p_op AND fence=p_fence AND state='held';
    IF ROW_COUNT()<>1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD does not match the reviewed owner';
    END IF;
    SELECT o.instance_id,o.grant_id INTO v_instance,v_grant FROM palimpsest_native_operations o
        JOIN palimpsest_native_instances i ON i.id=o.instance_id AND i.environment_id=o.environment_id
        WHERE o.id=p_op AND o.environment_id=p_env AND o.fence=p_fence AND o.phase='held' AND o.action='create'
            AND i.status='held' AND NOT i.historical AND i.server_id IS NULL FOR UPDATE;
    IF v_instance IS NULL OR EXISTS (SELECT 1 FROM palimpsest_native_effects WHERE operation_id=p_op)
       OR EXISTS (SELECT 1 FROM palimpsest_native_resources WHERE environment_id=p_env AND run_id IS NOT NULL AND state<>'absent') THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native effect or resource uncertainty requires exact reconciliation';
    END IF;
    SET v_digest=CONCAT('sha256:',SHA2(CONCAT(v_installation,p_env,p_receipt,v_actor,v_evidence),256));
    UPDATE palimpsest_native_state_schema SET revision=revision+1 WHERE singleton=1;
    UPDATE palimpsest_native_grant_usage SET revision=revision+1 WHERE environment_id=p_env AND grant_id=v_grant;
    UPDATE palimpsest_native_instances SET status='deleted',error_code='native_no_dispatch',updated_at=UTC_TIMESTAMP(6)
        WHERE id=v_instance;
    UPDATE palimpsest_native_operations SET phase='settled',receipt_digest=v_digest WHERE id=p_op;
    UPDATE palimpsest_native_environments SET operation_id=NULL,state='ready' WHERE environment_id=p_env;
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us)
        VALUES (p_receipt,v_installation,p_env,v_actor,'release-no-call-hold',v_digest,v_evidence,v_now);
    SELECT v_digest AS receipt_digest;
END
"""


async def install_hold_release(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("HOLD release requires the dedicated native database")
    definer = f"'{NATIVE_INNER_DEFINER}'@'%'"
    permissions = {
        "admin_receipts": "SELECT (receipt_id, actor, evidence_json, receipt_digest, installation_id, environment_id, action), INSERT",
        "environments": "SELECT (environment_id, operation_id, fence, state, revision), UPDATE (operation_id, state, revision)",
        "operations": "SELECT (id, instance_id, grant_id, environment_id, fence, phase, action), UPDATE (phase, receipt_digest)",
        "instances": "SELECT (id, environment_id, historical, status, server_id), UPDATE (status, error_code, updated_at)",
        "effects": "SELECT (operation_id)",
        "resources": "SELECT (environment_id, run_id, state)",
    }
    for suffix, privilege in permissions.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {definer}"))
    await ddl.execute(text(f"CREATE ROLE IF NOT EXISTS {OPERATOR_ROLE}"))
    await ddl.execute(text(_RELEASE))
    procedure = f"{NATIVE_DATABASE}.palimpsest_native_release_no_call_hold"
    for principal in (definer, OPERATOR_ROLE):
        await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {procedure} TO {principal}"))


async def release_no_call_hold(
    engine: AsyncEngine, environment: str, operation: str, fence: int, receipt: str, termination: str, review: str
) -> str:
    async def execute(conn: AsyncConnection) -> str:
        return (
            await conn.execute(
                text("CALL palimpsest_native_release_no_call_hold(:env, :op, :fence, :receipt, :termination, :review)"),
                {
                    "env": environment,
                    "op": operation,
                    "fence": fence,
                    "receipt": receipt,
                    "termination": termination,
                    "review": review,
                },
            )
        ).scalar_one()

    return await acknowledged_transaction(engine, execute)
