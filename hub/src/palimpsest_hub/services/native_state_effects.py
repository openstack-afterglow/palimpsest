"""One-shot effect and two-phase settlement transitions in the native privilege boundary."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_cleanup_scope import CLEANUP_SCOPE
from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    UnknownNativeCommit,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import EffectReceipt, ReceiptSpool, digest
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER

SHA256_PATTERN = r"^sha256:[0-9a-f]{64}$"
UUID_PATTERN = r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$"
ERROR_PATTERN = r"^[a-z][a-z0-9_]{0,63}$"

# Shared with operator reconciliation. Both callers lock the installation,
# environment, operation and grant gate before inspecting the instance.
TERMINAL_VARIABLES = """
    DECLARE v_run VARCHAR(71);
    DECLARE v_before VARCHAR(16);
    DECLARE v_server CHAR(36);
    DECLARE v_journal CHAR(71);
    DECLARE v_resume CHAR(36);
    DECLARE v_intent CHAR(71);
    DECLARE v_receipt CHAR(71);
    DECLARE v_outcome LONGTEXT;
    DECLARE v_review CHAR(71);
"""

ACTIVE_INSTALLATION = f"""
    SELECT s.installation_id INTO v_installation FROM palimpsest_native_state_schema s
        JOIN palimpsest_native_admin_receipts a ON a.installation_id=s.installation_id
            AND a.action='activate' AND a.receipt_digest=s.activation_receipt
        WHERE s.singleton=1 AND s.schema_version={NATIVE_SCHEMA_VERSION} AND s.writer_protocol={NATIVE_SCHEMA_VERSION}
            AND s.custody_mode='sql_active'
"""

LOCK_TERMINAL_INSTANCE = """
    SELECT run_id,status,server_id,CONCAT('sha256:',SHA2(sql_journal_json,256))
        INTO v_run,v_before,v_server,v_journal FROM palimpsest_native_instances
        WHERE id=v_instance AND environment_id=p_environment AND project_id=p_project
            AND created_by=p_actor AND NOT historical
            AND (grant_id=v_grant OR (v_kind IN ('delete','cleanup') AND grant_id=(
                SELECT JSON_VALUE(approval_json,'$.cleanup_of_grant_id') FROM palimpsest_native_grants
                WHERE environment_id=p_environment AND grant_id=v_grant))) FOR UPDATE;
"""

VALIDATE_TERMINAL = f"""
    IF v_run IS NULL OR p_terminal IS NULL OR p_terminal NOT IN ('retained','deleted','error')
        OR NOT (p_binding <=> v_journal)
        OR (p_error IS NOT NULL AND p_error NOT REGEXP BINARY '{ERROR_PATTERN}')
        OR (p_terminal='error' AND p_error IS NULL)
        OR EXISTS (SELECT 1 FROM palimpsest_native_effects
            WHERE operation_id=p_operation AND (state IN ('armed','uncertain') OR receipt_digest IS NULL))
        OR EXISTS (SELECT 1 FROM palimpsest_native_resources
            WHERE environment_id=p_environment AND run_id=v_run AND state IN ('planned','retiring','uncertain'))
        OR EXISTS (
            SELECT 1 FROM palimpsest_native_effects x WHERE x.operation_id=p_operation AND x.state='confirmed'
                AND x.action IN ('port-create','image-create','volume-create','nova-create')
                AND (x.provider_id IS NULL OR NOT EXISTS (
                    SELECT 1 FROM palimpsest_native_resources r WHERE r.environment_id=p_environment
                        AND r.run_id=v_run AND r.provider_id=x.provider_id AND r.state IN ('confirmed','absent'))))
        OR (v_kind='resume' AND v_resume IS NULL)
        OR (v_kind<>'resume' AND v_resume IS NOT NULL) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native terminal evidence is incomplete or mismatched';
    END IF;
    IF p_terminal='retained' THEN
        IF p_resource IS NULL OR p_resource NOT REGEXP BINARY '{UUID_PATTERN}'
            OR (v_kind='create' AND (
                (v_server IS NOT NULL AND v_server<>p_resource)
                OR NOT EXISTS (SELECT 1 FROM palimpsest_native_effects
                    WHERE operation_id=p_operation AND action='nova-create' AND state='confirmed'
                        AND provider_id=p_resource)
                OR NOT EXISTS (SELECT 1 FROM palimpsest_native_effects
                    WHERE operation_id=p_operation AND action='nova-suspend' AND state='confirmed')))
            OR (v_kind='resume' AND p_error IS NULL AND NOT EXISTS (
                SELECT 1 FROM palimpsest_native_effects WHERE operation_id=p_operation AND action='nova-resume'
                    AND state='confirmed' AND (provider_id IS NULL OR provider_id=p_resource)))
            OR (v_kind IN ('delete','cleanup') AND p_error IS NULL)
            OR (v_kind IN ('resume','delete','cleanup') AND (
                NOT (v_server <=> p_resource)
                OR EXISTS (SELECT 1 FROM palimpsest_native_effects WHERE operation_id=p_operation
                    AND action='nova-delete' AND state IN ('confirmed','absent')))) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='retained Nova allocation is not proven';
        END IF;
    ELSEIF p_resource IS NOT NULL OR EXISTS (SELECT 1 FROM palimpsest_native_resources
        WHERE environment_id=p_environment AND run_id=v_run AND state<>'absent')
        OR ((v_server IS NOT NULL OR EXISTS (SELECT 1 FROM palimpsest_native_effects
                 WHERE operation_id=p_operation AND action='nova-create' AND state='confirmed'))
            AND NOT EXISTS (SELECT 1 FROM palimpsest_native_effects WHERE operation_id=p_operation
                 AND action='nova-delete' AND state='absent' AND provider_id=COALESCE(v_server, (
                    SELECT provider_id FROM palimpsest_native_effects WHERE operation_id=p_operation
                        AND action='nova-create' AND state='confirmed')))) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native allocation absence is not proven';
    END IF;
    SET v_outcome=JSON_OBJECT('schema','palimpsest.native-terminal.v1','installation',v_installation,
        'environment',p_environment,'operation',p_operation,'fence',CAST(p_fence AS UNSIGNED),'owner',p_owner,
        'controller',p_controller,'actor',p_actor,'project',p_project,'instance',v_instance,'run',v_run,
        'action',v_kind,'intent',v_intent,'resume_request',v_resume,'status',p_terminal,
        'server_id',p_resource,'error_code',p_error,'evidence_digest',p_binding,'review_digest',v_review);
    SET v_receipt=CONCAT('sha256:',SHA2(v_outcome,256));
"""

PUBLISH_TERMINAL = """
    UPDATE palimpsest_native_instances SET status=p_terminal, server_id=p_resource,
        error_code=p_error, updated_at=UTC_TIMESTAMP(6) WHERE id=v_instance;
    IF v_resume IS NOT NULL THEN
        UPDATE palimpsest_native_resume_requests SET terminal_status=p_terminal, terminal_receipt_digest=v_receipt
            WHERE project_id=p_project AND instance_id=v_instance AND request_id=v_resume
                AND terminal_status IS NULL AND terminal_receipt_digest IS NULL;
        IF ROW_COUNT()<>1 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native resume has no exact unresolved intent';
        END IF;
    END IF;
    UPDATE palimpsest_native_operations SET phase='settled',settlement_json=v_outcome,
        settlement_digest=v_receipt,receipt_digest=v_receipt WHERE id=p_operation;
    UPDATE palimpsest_native_environments SET state='ready',operation_id=NULL WHERE environment_id=p_environment;
"""

TERMINAL_PERMISSIONS = {
    "environments": "UPDATE (operation_id)",
    "operations": "SELECT (intent_digest, resume_request_id, receipt_digest, settlement_json), "
    "UPDATE (settlement_json, receipt_digest)",
    "effects": "SELECT (action, provider_id, receipt_digest)",
    "instances": "SELECT (environment_id, project_id, created_by, grant_id, historical, run_id, status, server_id, "
    "sql_journal_json), UPDATE (server_id)",
    "resources": "SELECT (environment_id, run_id, state)",
    "resume_requests": "SELECT (project_id, instance_id, request_id, terminal_status, terminal_receipt_digest), "
    "UPDATE (terminal_status, terminal_receipt_digest)",
}


_STEPS = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_transition(
    IN p_transition VARCHAR(16), IN p_environment CHAR(36), IN p_operation CHAR(36), IN p_fence BIGINT UNSIGNED,
    IN p_owner CHAR(36), IN p_controller VARCHAR(64), IN p_actor CHAR(32), IN p_project CHAR(32),
    IN p_seq INT UNSIGNED, IN p_action VARCHAR(32), IN p_key CHAR(71), IN p_binding CHAR(71),
    IN p_resource CHAR(36), IN p_receipt CHAR(71), IN p_terminal VARCHAR(16), IN p_error VARCHAR(64)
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
    DECLARE v_staged CHAR(71);
    DECLARE v_saved LONGTEXT;
    {TERMINAL_VARIABLES}
    {ACTIVE_INSTALLATION} FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native schema is not active';
    END IF;
    IF p_transition='receipt' THEN
        SELECT receipt_digest,settlement_json FROM palimpsest_native_operations o
        WHERE o.id=p_operation AND o.environment_id=p_environment AND o.fence=p_fence
            AND o.owner_nonce=p_owner AND o.controller_id=p_controller AND o.user_id=p_actor AND o.project_id=p_project
            AND o.phase='settled' AND o.settlement_digest=p_receipt AND o.receipt_digest=p_receipt
            AND CONCAT('sha256:',SHA2(o.settlement_json,256))=p_receipt
            AND NOT EXISTS (SELECT 1 FROM palimpsest_native_environments e
                WHERE e.environment_id=p_environment AND e.operation_id=p_operation)
            AND (o.resume_request_id IS NULL OR EXISTS (
                SELECT 1 FROM palimpsest_native_resume_requests r WHERE r.request_id=o.resume_request_id
                  AND r.project_id=p_project AND r.instance_id=o.instance_id AND r.terminal_receipt_digest=p_receipt
                  AND r.terminal_status=JSON_UNQUOTE(JSON_EXTRACT(o.settlement_json,'$.status'))));
        LEAVE step;
    END IF;
    UPDATE palimpsest_native_environments SET revision=revision+1
        WHERE environment_id=p_environment AND operation_id=p_operation AND fence=p_fence
            AND user_id=p_actor AND project_id=p_project AND state IN ('owned','settling');
    IF ROW_COUNT() <> 1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale native environment owner';
    END IF;
    SELECT instance_id, phase, action, grant_id, deadline_us, intent_digest, resume_request_id,
        settlement_digest,settlement_json
        INTO v_instance, v_phase, v_kind, v_grant, v_deadline, v_intent, v_resume,v_staged,v_saved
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
                'port-create','carrier-stage','carrier-start','image-create','image-upload','volume-create',
                'ceph-add','ssh-add',
                'enrollment-create','nova-create','nova-resume','nova-suspend','nova-delete','volume-delete',
                'port-delete','image-delete','ceph-remove','ssh-remove','enrollment-revoke','carrier-remove'
            ) OR (p_action='nova-resume' AND v_kind<>'resume')
            OR (p_action IN ('nova-create','nova-suspend') AND v_kind<>'create')
            OR v_now>=v_deadline THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native one-shot effect';
        END IF;
        IF p_action IN ('nova-delete','volume-delete','port-delete','image-delete','ceph-remove','ssh-remove',
                       'enrollment-revoke','carrier-remove') THEN
            IF v_now>=v_cleanup OR (v_grant_state<>'eligible' AND EXISTS (
                SELECT 1 FROM palimpsest_native_grants WHERE environment_id=p_environment AND grant_id=v_grant
                  AND JSON_VALUE(approval_json,'$.cleanup_of_grant_id') IS NOT NULL)) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native cleanup approval expired';
            END IF;
        ELSEIF v_kind IN ('delete','cleanup') OR v_grant_state<>'eligible' OR v_now>=v_expiry THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native allocation or resume approval is no longer eligible';
        END IF;
        IF v_kind='cleanup' AND NOT COALESCE(({CLEANUP_SCOPE}),FALSE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native held cleanup effect is outside its exact permit';
        END IF;
        SELECT COALESCE(MAX(effect_seq),0), COUNT(IF(state IN ('armed','uncertain'),1,NULL)) INTO v_armed, v_unresolved
            FROM palimpsest_native_effects WHERE operation_id=p_operation;
        IF p_seq<>v_armed+1 OR v_unresolved<>0 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native predecessor effect is unresolved or out of sequence';
        END IF;
        INSERT INTO palimpsest_native_effects (operation_id,effect_seq,one_shot_key,binding_digest,action,state,provider_id,created_us)
            VALUES (p_operation,p_seq,p_key,p_binding,p_action,'armed',IF(v_kind='cleanup',p_resource,NULL),v_now);
    ELSEIF p_transition='checkpoint' AND v_phase='executing' THEN
        IF p_receipt IS NULL OR p_receipt NOT REGEXP BINARY '^sha256:[0-9a-f]{{64}}$'
            OR (p_resource IS NOT NULL AND p_resource NOT REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$')
            OR p_terminal IS NULL OR p_terminal NOT IN ('confirmed','no_call','uncertain','absent') THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native effect checkpoint evidence';
        END IF;
        UPDATE palimpsest_native_effects SET state=p_terminal, provider_id=p_resource, receipt_digest=p_receipt
            WHERE operation_id=p_operation AND effect_seq=p_seq AND one_shot_key=p_key AND binding_digest=p_binding
                AND state='armed' AND (v_kind<>'cleanup' OR provider_id <=> p_resource);
        IF ROW_COUNT()<>1 THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale or duplicate native effect checkpoint';
        END IF;
    ELSEIF (p_transition='stage' AND v_phase='executing') OR (p_transition='finalize' AND v_phase='settling') THEN
        {LOCK_TERMINAL_INSTANCE}
        IF NOT ((v_kind='create' AND v_before='creating') OR (v_kind='resume' AND v_before='resuming')
             OR (v_kind IN ('delete','cleanup') AND v_before='deleting')) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native terminal instance is not in the expected phase';
        END IF;
        {VALIDATE_TERMINAL}
        IF p_transition='stage' THEN
            UPDATE palimpsest_native_operations SET phase='settling', settlement_digest=v_receipt,
                settlement_json=v_outcome WHERE id=p_operation;
            UPDATE palimpsest_native_environments SET state='settling' WHERE environment_id=p_environment;
        ELSE
            IF NOT (p_receipt <=> v_receipt) OR NOT (v_staged <=> v_receipt)
                OR NOT (BINARY v_saved <=> BINARY v_outcome) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native terminal publication differs from staged evidence';
            END IF;
            {PUBLISH_TERMINAL}
        END IF;
        SELECT v_receipt AS receipt_digest, v_outcome AS settlement_json;
        LEAVE step;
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
        "admin_receipts": "SELECT (installation_id, environment_id, action, receipt_digest, evidence_json)",
        "environments": "SELECT (environment_id, operation_id, fence, user_id, project_id, state, revision), UPDATE (state, revision)",
        "operations": "SELECT (id, instance_id, phase, action, grant_id, deadline_us, settlement_digest, environment_id, fence, owner_nonce, user_id, project_id, controller_id), UPDATE (phase, settlement_digest)",
        "grants": "SELECT (environment_id, grant_id, approval_json, expires_us, cleanup_expires_us)",
        "grant_usage": "SELECT (environment_id, grant_id, state, revision), UPDATE (revision)",
        "effects": "SELECT (operation_id, effect_seq, one_shot_key, binding_digest, state), INSERT, UPDATE (state, provider_id, receipt_digest)",
        "instances": "SELECT (id), UPDATE (status, error_code, updated_at)",
    }
    for suffix, privilege in permissions.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {definer}"))
    for suffix, privilege in TERMINAL_PERMISSIONS.items():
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
    step: Literal["claim", "arm", "checkpoint", "hold"],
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
                    ":actor, :project, :seq, :action, :key, :binding, :resource, :receipt, :terminal, NULL)"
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


@dataclass(frozen=True, slots=True)
class TerminalOutcome:
    status: Literal["retained", "deleted", "error"]
    server_id: str | None = None
    error_code: str | None = None
    evidence_digest: str | None = None

    def __post_init__(self) -> None:
        if (
            self.status not in {"retained", "deleted", "error"}
            or (self.status == "retained") != (self.server_id is not None)
            or (self.status == "error" and self.error_code is None)
            or (self.server_id is not None and not re.fullmatch(UUID_PATTERN, self.server_id))
            or (self.error_code is not None and not re.fullmatch(ERROR_PATTERN, self.error_code))
            or (self.evidence_digest is not None and not re.fullmatch(SHA256_PATTERN, self.evidence_digest))
        ):
            raise NativeStateError("invalid native terminal projection")


@dataclass(frozen=True, slots=True)
class TerminalReceipt:
    digest: str
    document: str


def _terminal_receipt(row, fence: ExecutorFence, outcome: TerminalOutcome) -> TerminalReceipt:
    if row is None:
        raise NativeStateError("matching native terminal receipt is unavailable; HOLD")
    receipt, document = row
    try:
        value = json.loads(document)
        expected = {
            "schema": "palimpsest.native-terminal.v1",
            "environment": fence.environment,
            "operation": fence.operation,
            "fence": fence.fence,
            "owner": fence.owner,
            "controller": fence.controller,
            "actor": fence.actor,
            "project": fence.project,
            "status": outcome.status,
            "server_id": outcome.server_id,
            "error_code": outcome.error_code,
            "evidence_digest": outcome.evidence_digest,
            "review_digest": None,
        }
        ids = ("installation", "instance", "run", "action", "intent", "resume_request")
        mismatches = [key for key, wanted in expected.items() if value.get(key) != wanted]
        if (
            receipt != "sha256:" + hashlib.sha256(document.encode()).hexdigest()
            or value.keys() != {*expected, *ids}
            or mismatches
            or any(not value[key] for key in ids[:-1])
            or (value["action"] == "resume") != (value["resume_request"] is not None)
        ):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise NativeStateError("incomplete or mismatched native terminal receipt; HOLD") from None
    return TerminalReceipt(receipt, document)


async def settle_operation(engine: AsyncEngine, fence: ExecutorFence, outcome: TerminalOutcome) -> TerminalReceipt:
    """Stage exact evidence then publish atomically; never repeat an unknown commit."""

    async def execute(conn: AsyncConnection, step: str, receipt: str | None = None) -> TerminalReceipt:
        row = (
            await conn.execute(
                text(
                    "CALL palimpsest_native_transition(:step, :environment, :operation, :fence, :owner, :controller, "
                    ":actor, :project, NULL, NULL, NULL, :binding, :resource, :receipt, :terminal, :error)"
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
                    "binding": outcome.evidence_digest,
                    "resource": outcome.server_id,
                    "receipt": receipt,
                    "terminal": outcome.status,
                    "error": outcome.error_code,
                },
            )
        ).one_or_none()
        return _terminal_receipt(row, fence, outcome)

    staged = await acknowledged_transaction(engine, lambda conn: execute(conn, "stage"))

    async def check(conn: AsyncConnection, step: str) -> TerminalReceipt:
        actual = await execute(conn, step, staged.digest)
        if actual != staged:
            raise NativeStateError("native terminal receipt differs from acknowledged stage; HOLD")
        return actual

    try:
        return await acknowledged_transaction(engine, lambda conn: check(conn, "finalize"))
    except UnknownNativeCommit:
        try:
            async with engine.connect() as conn:
                await require_mariadb(conn)
                return await check(conn, "receipt")
        except SQLAlchemyError:
            raise NativeStateError("native terminal receipt could not be read from the writer; HOLD") from None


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
    result_state: Literal["confirmed", "absent"] = "confirmed",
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
        response_class="absent"
        if result_state == "absent"
        else ("assigned" if resource_id is not None else "confirmed"),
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
        result_state=result_state,
    )
    return resource_id
