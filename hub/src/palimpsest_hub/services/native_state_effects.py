"""One-shot effect and two-phase settlement transitions in the native privilege boundary."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import EffectReceipt, ReceiptSpool, digest
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER

_STEPS = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_transition(
    IN p_transition VARCHAR(16), IN p_environment CHAR(36), IN p_operation CHAR(36), IN p_fence BIGINT UNSIGNED,
    IN p_owner CHAR(36), IN p_controller VARCHAR(64), IN p_actor CHAR(32), IN p_project CHAR(32),
    IN p_seq INT UNSIGNED, IN p_action VARCHAR(32), IN p_key CHAR(71), IN p_binding CHAR(71),
    IN p_resource CHAR(36), IN p_receipt CHAR(71), IN p_terminal VARCHAR(16)
) SQL SECURITY DEFINER MODIFIES SQL DATA
step: BEGIN
    DECLARE v_installation CHAR(36);
    DECLARE v_grant VARCHAR(64);
    DECLARE v_instance CHAR(36);
    DECLARE v_phase VARCHAR(16);
    DECLARE v_kind VARCHAR(16);
    DECLARE v_unresolved INT;
    DECLARE v_grant_state VARCHAR(16);
    DECLARE v_armed INT;
    DECLARE v_deadline BIGINT UNSIGNED;
    DECLARE v_cleanup BIGINT UNSIGNED;
    DECLARE v_expiry BIGINT UNSIGNED;
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
    SELECT s.installation_id INTO v_installation FROM palimpsest_native_state_schema s
        JOIN palimpsest_native_admin_receipts a ON a.installation_id=s.installation_id
            AND a.action='activate' AND a.receipt_digest=s.activation_receipt
        WHERE s.singleton=1 AND s.schema_version={NATIVE_SCHEMA_VERSION} AND s.writer_protocol={NATIVE_SCHEMA_VERSION}
            AND s.custody_mode='sql_active' FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native schema is not active';
    END IF;
    UPDATE palimpsest_native_environments SET revision=revision+1
        WHERE environment_id=p_environment AND operation_id=p_operation AND fence=p_fence
            AND user_id=p_actor AND project_id=p_project AND state IN ('owned','settling');
    IF ROW_COUNT() <> 1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale native environment owner';
    END IF;
    SELECT instance_id, phase, action, grant_id, deadline_us
        INTO v_instance, v_phase, v_kind, v_grant, v_deadline
        FROM palimpsest_native_operations
        WHERE id=p_operation AND environment_id=p_environment AND fence=p_fence AND owner_nonce=p_owner
          AND user_id=p_actor AND project_id=p_project AND controller_id=p_controller FOR UPDATE;
    IF v_instance IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale native executor';
    END IF;
    SELECT expires_us, cleanup_expires_us INTO v_expiry, v_cleanup FROM palimpsest_native_grants
        WHERE environment_id=p_environment AND grant_id=v_grant;
    SELECT state INTO v_grant_state FROM palimpsest_native_grant_usage
        WHERE environment_id=p_environment AND grant_id=v_grant FOR UPDATE;
    IF v_grant_state IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='missing native grant gate';
    END IF;
    UPDATE palimpsest_native_state_schema SET revision=revision+1 WHERE singleton=1;
    UPDATE palimpsest_native_grant_usage SET revision=revision+1 WHERE environment_id=p_environment AND grant_id=v_grant;
    IF p_transition='claim' AND v_phase='accepted' AND v_now<v_deadline THEN
        UPDATE palimpsest_native_operations SET phase='executing' WHERE id=p_operation;
    ELSEIF p_transition='arm' AND v_phase='executing' THEN
        IF p_seq IS NULL OR p_seq=0 OR p_key IS NULL OR p_binding IS NULL
            OR p_key NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$'
            OR p_binding NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$'
            OR p_action IS NULL OR p_action NOT IN (
                'port-create','carrier-start','image-upload','volume-create','ceph-add','ssh-add',
                'enrollment-create','nova-create','nova-resume','nova-suspend','nova-delete','volume-delete',
                'port-delete','image-delete','ceph-remove','ssh-remove','enrollment-revoke','carrier-remove'
            ) OR (p_action='nova-resume' AND v_kind<>'resume')
            OR (p_action IN ('nova-create','nova-suspend') AND v_kind<>'create')
            OR v_now>=v_deadline THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native one-shot effect';
        END IF;
        IF p_action IN ('nova-delete','volume-delete','port-delete','image-delete','ceph-remove','ssh-remove',
                       'enrollment-revoke','carrier-remove') THEN
            IF v_now>=v_cleanup THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup approval expired';
            END IF;
        ELSEIF v_kind IN ('delete','cleanup') OR v_grant_state<>'eligible' OR v_now>=v_expiry THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native allocation or resume approval is no longer eligible';
        END IF;
        SELECT COALESCE(MAX(effect_seq),0), COUNT(IF(state IN ('armed','uncertain'),1,NULL)) INTO v_armed, v_unresolved
            FROM palimpsest_native_effects WHERE operation_id=p_operation;
        IF p_seq<>v_armed+1 OR v_unresolved<>0 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native predecessor effect is unresolved or out of sequence';
        END IF;
        INSERT INTO palimpsest_native_effects (operation_id,effect_seq,one_shot_key,binding_digest,action,state,created_us)
            VALUES (p_operation,p_seq,p_key,p_binding,p_action,'armed',v_now);
    ELSEIF p_transition='checkpoint' AND v_phase='executing' THEN
        IF p_receipt IS NULL OR p_receipt NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$'
            OR (p_resource IS NOT NULL AND p_resource NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$')
            OR p_terminal IS NULL OR p_terminal NOT IN ('confirmed','no_call','uncertain','absent') THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native effect checkpoint evidence';
        END IF;
        UPDATE palimpsest_native_effects SET state=p_terminal, provider_id=p_resource, receipt_digest=p_receipt
            WHERE operation_id=p_operation AND effect_seq=p_seq AND one_shot_key=p_key AND binding_digest=p_binding
                AND state='armed';
        IF ROW_COUNT()<>1 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale or duplicate native effect checkpoint';
        END IF;
    ELSEIF p_transition='stage' AND v_phase='executing' THEN
        IF p_receipt IS NULL OR p_receipt NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$' OR
           EXISTS (SELECT 1 FROM palimpsest_native_effects WHERE operation_id=p_operation AND state IN ('armed','uncertain')) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native settlement evidence is incomplete';
        END IF;
        UPDATE palimpsest_native_operations SET phase='settling', settlement_digest=p_receipt WHERE id=p_operation;
        UPDATE palimpsest_native_environments SET state='settling' WHERE environment_id=p_environment;
    ELSEIF p_transition='hold' AND v_phase IN ('accepted','executing','settling') THEN
        UPDATE palimpsest_native_operations SET phase='held' WHERE id=p_operation;
        UPDATE palimpsest_native_environments SET state='held' WHERE environment_id=p_environment;
        UPDATE palimpsest_native_instances SET status='held', error_code='native_operation_held', updated_at=UTC_TIMESTAMP(6)
            WHERE id=v_instance;
    ELSE
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='unknown, no longer eligible, or already committed native transition';
    END IF;
    SELECT p_operation AS operation_id, p_fence AS fence, p_seq AS effect_seq;
END
"""


async def install_transition_routine(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("effect routines require the dedicated native database")
    definer = f"'{NATIVE_INNER_DEFINER}'@'%'"
    permissions = {
        "state_schema": "SELECT (singleton, installation_id, schema_version, writer_protocol, custody_mode, activation_receipt, revision), UPDATE (revision)",
        "admin_receipts": "SELECT (installation_id, action, receipt_digest)",
        "environments": "SELECT (environment_id, operation_id, fence, user_id, project_id, state, revision), UPDATE (state, revision)",
        "operations": "SELECT (id, instance_id, phase, action, grant_id, deadline_us, settlement_digest, environment_id, fence, owner_nonce, user_id, project_id, controller_id), UPDATE (phase, settlement_digest)",
        "grants": "SELECT (environment_id, grant_id, expires_us, cleanup_expires_us)",
        "grant_usage": "SELECT (environment_id, grant_id, state, revision), UPDATE (revision)",
        "effects": "SELECT (operation_id, effect_seq, one_shot_key, binding_digest, state), INSERT, UPDATE (state, provider_id, receipt_digest)",
        "instances": "SELECT (id), UPDATE (status, error_code, updated_at)",
    }
    for suffix, privilege in permissions.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {definer}"))
    await ddl.execute(text(_STEPS))
    routine = f"{NATIVE_DATABASE}.palimpsest_native_transition"
    for principal in (definer, f"'{NATIVE_API}'@'%'"):
        await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {routine} TO {principal}"))


@dataclass(frozen=True, slots=True)
class ExecutorFence:
    environment: str
    operation: str
    fence: int
    owner: str
    controller: str
    actor: str
    project: str


async def transition(
    engine: AsyncEngine,
    fence: ExecutorFence,
    step: Literal["claim", "arm", "checkpoint", "stage", "hold"],
    *,
    sequence: int | None = None,
    action: str | None = None,
    key: str | None = None,
    binding: str | None = None,
    resource: str | None = None,
    receipt: str | None = None,
    result_state: str | None = None,
) -> None:
    async def execute(conn: AsyncConnection) -> None:
        row = (
            await conn.execute(
                text(
                    "CALL palimpsest_native_transition(:step, :environment, :operation, :fence, :owner, :controller, "
                    ":actor, :project, :seq, :action, :key, :binding, :resource, :receipt, :terminal)"
                ),
                {
                    "step": step,
                    "environment": fence.environment,
                    "operation": fence.operation,
                    "fence": fence.fence,
                    "owner": fence.owner,
                    "controller": fence.controller,
                    "actor": fence.actor,
                    "project": fence.project,
                    "seq": sequence,
                    "action": action,
                    "key": key,
                    "binding": binding,
                    "resource": resource,
                    "receipt": receipt,
                    "terminal": result_state,
                },
            )
        ).one()
        if tuple(row) != (fence.operation, fence.fence, sequence):
            raise NativeStateError("native effect transaction returned mismatched authority; HOLD")

    await acknowledged_transaction(engine, execute)


async def dispatch_effect(
    engine: AsyncEngine,
    fence: ExecutorFence,
    spool: ReceiptSpool,
    *,
    installation: str,
    sequence: int,
    action: str,
    binding: str,
    provide: Callable[[], Awaitable[tuple[str | None, str | None]]],
) -> str | None:
    """Execute one provider call only after acknowledged SQL and mount validation."""
    spool.preflight()
    key = digest({"action": action, "binding": binding, "operation": fence.operation})
    await transition(engine, fence, "arm", sequence=sequence, action=action, binding=binding, key=key)
    spool.preflight()
    resource_id, request_id = await provide()
    receipt = EffectReceipt(
        installation=installation,
        environment=fence.environment,
        operation=fence.operation,
        fence=fence.fence,
        effect=sequence,
        controller=fence.controller,
        binding_digest=binding,
        provider_request_id=request_id,
        resource_id=resource_id,
        response_class="assigned" if resource_id is not None else "confirmed",
    )
    saved = spool.record(receipt)
    await transition(
        engine,
        fence,
        "checkpoint",
        sequence=sequence,
        key=key,
        binding=binding,
        resource=resource_id,
        receipt=saved,
        result_state="confirmed",
    )
    return resource_id
