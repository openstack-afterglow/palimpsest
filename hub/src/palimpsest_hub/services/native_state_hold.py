"""Named-operator reconciliation of a stopped native executor, with immutable audit evidence."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import fields

from palimpsest_local.cloud_env import CloudEnvError
from palimpsest_local.native_material import private_directory, read_private_at
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_DATABASE,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_effects import (
    ACTIVE_INSTALLATION,
    LOCK_TERMINAL_INSTANCE,
    PUBLISH_TERMINAL,
    SHA256_PATTERN,
    TERMINAL_VARIABLES,
    UUID_PATTERN,
    VALIDATE_TERMINAL,
    TerminalOutcome,
)
from palimpsest_hub.services.native_state_evidence import (
    EffectReceipt,
    NativeEvidenceError,
    ReceiptSpool,
    canonical_json,
)
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER

OPERATOR_ROLE = "palimpsest_native_operator"
OPERATOR_USER = re.compile(r"palimpsest_native_op_[a-z0-9][a-z0-9_-]{0,40}", re.ASCII)

_RELEASE = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_reconcile_hold(
    IN p_environment CHAR(36), IN p_operation CHAR(36), IN p_fence BIGINT UNSIGNED,
    IN p_receipt CHAR(36), IN p_termination CHAR(71), IN p_review CHAR(71), IN p_no_call BOOLEAN,
    IN p_terminal VARCHAR(16), IN p_resource CHAR(36), IN p_error VARCHAR(64), IN p_binding CHAR(71),
    IN p_effects LONGTEXT, IN p_resources LONGTEXT
) SQL SECURITY DEFINER MODIFIES SQL DATA
release_hold: BEGIN
    DECLARE v_actor VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(), '@', 1);
    DECLARE v_installation CHAR(36);
    DECLARE v_instance CHAR(36);
    DECLARE v_grant VARCHAR(64);
    DECLARE v_kind VARCHAR(16);
    DECLARE v_phase VARCHAR(16);
    DECLARE v_env_before VARCHAR(16);
    DECLARE v_staged CHAR(71);
    DECLARE p_owner CHAR(36);
    DECLARE p_controller VARCHAR(64);
    DECLARE p_actor CHAR(32);
    DECLARE p_project CHAR(32);
    DECLARE v_old_actor VARCHAR(128);
    DECLARE v_old_request CHAR(71);
    DECLARE v_old_evidence LONGTEXT;
    DECLARE v_request CHAR(71);
    DECLARE v_evidence LONGTEXT;
    DECLARE v_effect_evidence LONGTEXT DEFAULT '[]';
    DECLARE v_resource_evidence LONGTEXT DEFAULT '[]';
    DECLARE v_index INT DEFAULT 0;
    DECLARE v_item LONGTEXT;
    DECLARE v_seq INT UNSIGNED;
    DECLARE v_key CHAR(71);
    DECLARE v_binding CHAR(71);
    DECLARE v_state VARCHAR(16);
    DECLARE v_previous VARCHAR(16);
    DECLARE v_provider VARCHAR(128);
    DECLARE v_readback CHAR(71);
    DECLARE v_spool CHAR(71);
    DECLARE v_spool_bytes TEXT;
    DECLARE v_resource_evidence_json LONGTEXT;
    DECLARE v_ceph_key CHAR(64);
    DECLARE v_resource_kind VARCHAR(32);
    DECLARE v_role VARCHAR(71);
    DECLARE v_incarnation BIGINT UNSIGNED;
    DECLARE v_now BIGINT UNSIGNED DEFAULT CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED);
    {TERMINAL_VARIABLES}
    IF v_actor NOT REGEXP BINARY '^{OPERATOR_USER.pattern}$'
       OR p_environment IS NULL OR p_environment NOT REGEXP BINARY '{UUID_PATTERN}'
       OR p_operation IS NULL OR p_operation NOT REGEXP BINARY '{UUID_PATTERN}'
       OR p_receipt IS NULL OR p_receipt NOT REGEXP BINARY '{UUID_PATTERN}'
       OR p_fence IS NULL OR p_fence=0
       OR p_termination IS NULL OR p_termination NOT REGEXP BINARY '{SHA256_PATTERN}'
       OR p_review IS NULL OR p_review NOT REGEXP BINARY '{SHA256_PATTERN}'
       OR p_no_call IS NULL OR p_no_call NOT IN (0,1)
       OR p_effects IS NULL OR OCTET_LENGTH(p_effects)>131072 OR NOT JSON_VALID(p_effects)
       OR p_resources IS NULL OR OCTET_LENGTH(p_resources)>32768 OR NOT JSON_VALID(p_resources) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD reconciliation identity or evidence invalid';
    END IF;
    IF JSON_TYPE(p_effects)<>'ARRAY' OR JSON_TYPE(p_resources)<>'ARRAY'
       OR JSON_LENGTH(p_effects)>64 OR JSON_LENGTH(p_resources)>64 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD reconciliation evidence exceeds its bounds';
    END IF;
    IF p_terminal IS NULL AND (p_no_call OR p_resource IS NOT NULL OR p_error IS NOT NULL OR p_binding IS NOT NULL) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD review cannot include an unrequested terminal result';
    END IF;
    {ACTIVE_INSTALLATION} FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD authority unavailable';
    END IF;
    SET v_request=CONCAT('sha256:',SHA2(JSON_OBJECT('schema','palimpsest.native-hold-review.v1',
        'installation',v_installation,'environment',p_environment,'operation',p_operation,'fence',p_fence,
        'actor',v_actor,'receipt',p_receipt,'process_termination',p_termination,'review_evidence',p_review,
        'no_call',p_no_call,'status',p_terminal,'server_id',p_resource,'error_code',p_error,'journal',p_binding,
        'effects',p_effects,'resources',p_resources),256));
    SELECT actor,JSON_VALUE(evidence_json,'$.request_digest'),evidence_json,receipt_digest
        INTO v_old_actor,v_old_request,v_old_evidence,v_review
        FROM palimpsest_native_admin_receipts WHERE receipt_id=p_receipt AND installation_id=v_installation
            AND environment_id=p_environment AND action='reconcile-hold';
    IF v_review IS NOT NULL THEN
        IF NOT (BINARY v_old_actor <=> BINARY v_actor) OR NOT (v_old_request <=> v_request)
            OR NOT (v_review <=> CONCAT('sha256:',SHA2(
                CONCAT(v_installation,p_environment,p_receipt,v_actor,v_old_evidence),256))) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD receipt is bound to another review';
        END IF;
        SELECT v_review AS receipt_digest;
        LEAVE release_hold;
    END IF;
    SELECT state INTO v_env_before FROM palimpsest_native_environments WHERE environment_id=p_environment
        AND operation_id=p_operation AND fence=p_fence AND state IN ('owned','settling','held') FOR UPDATE;
    IF v_env_before IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD does not match the reviewed owner';
    END IF;
    IF p_terminal IS NULL AND JSON_LENGTH(p_effects)+JSON_LENGTH(p_resources)=0 AND v_env_before<>'held' THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='empty native evidence review requires an already held owner';
    END IF;
    UPDATE palimpsest_native_state_schema SET revision=revision+1 WHERE singleton=1;
    UPDATE palimpsest_native_environments SET revision=revision+1 WHERE environment_id=p_environment;
    SELECT instance_id,grant_id,action,phase,settlement_digest,intent_digest,resume_request_id,
        owner_nonce,controller_id,user_id,project_id
        INTO v_instance,v_grant,v_kind,v_phase,v_staged,v_intent,v_resume,p_owner,p_controller,p_actor,p_project
        FROM palimpsest_native_operations WHERE id=p_operation AND environment_id=p_environment AND fence=p_fence
        AND ((v_env_before='held' AND phase='held') OR (v_env_before='settling' AND phase='settling')
             OR (v_env_before='owned' AND phase IN ('accepted','executing'))) FOR UPDATE;
    IF v_instance IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD does not match the reviewed operation';
    END IF;
    UPDATE palimpsest_native_grant_usage SET revision=revision+1 WHERE environment_id=p_environment AND grant_id=v_grant;
    IF ROW_COUNT()<>1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='missing native grant gate';
    END IF;
    {LOCK_TERMINAL_INSTANCE}
    IF v_before IS NULL OR NOT (v_before='held' OR (v_kind='create' AND v_before='creating')
        OR (v_kind='resume' AND v_before='resuming') OR (v_kind IN ('delete','cleanup') AND v_before='deleting')) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native HOLD instance does not match the reviewed lifecycle';
    END IF;
    IF p_no_call THEN
        IF v_kind<>'create' OR v_server IS NOT NULL OR p_terminal<>'deleted' OR p_resource IS NOT NULL
            OR NOT (p_error <=> 'native_no_dispatch') OR JSON_LENGTH(p_effects)<>0 OR JSON_LENGTH(p_resources)<>0
            OR EXISTS (SELECT 1 FROM palimpsest_native_effects WHERE operation_id=p_operation) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native effect uncertainty requires exact reconciliation';
        END IF;
        SET p_binding=v_journal;
    END IF;
    WHILE v_index<JSON_LENGTH(p_effects) DO
        SET v_item=JSON_EXTRACT(p_effects,CONCAT('$[',v_index,']'));
        IF JSON_TYPE(v_item)<>'OBJECT' OR JSON_LENGTH(v_item)<>7
            OR NOT JSON_CONTAINS_PATH(v_item,'all','$.sequence','$.one_shot_key','$.binding_digest',
                '$.state','$.provider_id','$.outcome_evidence','$.spool_receipt')
            OR COALESCE(JSON_TYPE(JSON_EXTRACT(v_item,'$.sequence')),'')<>'INTEGER'
            OR COALESCE(JSON_TYPE(JSON_EXTRACT(v_item,'$.spool_receipt')),'NULL') NOT IN ('NULL','STRING') THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native effect reconciliation shape';
        END IF;
        SET v_seq=JSON_VALUE(v_item,'$.sequence'),v_key=JSON_VALUE(v_item,'$.one_shot_key'),
            v_binding=JSON_VALUE(v_item,'$.binding_digest'),v_state=JSON_VALUE(v_item,'$.state'),
            v_provider=JSON_VALUE(v_item,'$.provider_id'),v_readback=JSON_VALUE(v_item,'$.outcome_evidence'),
            v_spool_bytes=JSON_VALUE(v_item,'$.spool_receipt'),v_spool=NULL,v_previous=NULL;
        IF v_seq IS NULL OR v_seq=0 OR v_key IS NULL OR v_key NOT REGEXP BINARY '{SHA256_PATTERN}'
            OR v_binding IS NULL OR v_binding NOT REGEXP BINARY '{SHA256_PATTERN}'
            OR v_state IS NULL OR v_state NOT IN ('confirmed','no_call','absent')
            OR v_readback IS NULL OR v_readback NOT REGEXP BINARY '{SHA256_PATTERN}'
            OR (v_provider IS NOT NULL AND v_provider NOT REGEXP BINARY '{UUID_PATTERN}')
            OR (v_state='no_call' AND v_provider IS NOT NULL) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native effect reconciliation evidence';
        END IF;
        SELECT state INTO v_previous FROM palimpsest_native_effects WHERE operation_id=p_operation
            AND effect_seq=v_seq AND one_shot_key=v_key AND binding_digest=v_binding
            AND state IN ('armed','uncertain') AND (provider_id IS NULL OR provider_id=v_provider) FOR UPDATE;
        IF v_previous IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='effect does not match the reviewed native intent';
        END IF;
        IF v_spool_bytes IS NOT NULL THEN
            IF NOT COALESCE(OCTET_LENGTH(v_spool_bytes)<=2048
                 AND JSON_VALID(v_spool_bytes) AND JSON_TYPE(v_spool_bytes)='OBJECT'
                 AND JSON_LENGTH(v_spool_bytes)=12
                 AND JSON_CONTAINS_PATH(v_spool_bytes,'all','$.schema','$.installation','$.environment',
                     '$.operation','$.fence','$.effect','$.controller','$.binding_digest',
                     '$.resource_id','$.provider_request_id','$.observed_us','$.response_class')
                 AND JSON_TYPE(JSON_EXTRACT(v_spool_bytes,'$.fence'))='INTEGER'
                 AND JSON_TYPE(JSON_EXTRACT(v_spool_bytes,'$.effect'))='INTEGER'
                 AND JSON_TYPE(JSON_EXTRACT(v_spool_bytes,'$.provider_request_id')) IN ('NULL','STRING')
                 AND JSON_TYPE(JSON_EXTRACT(v_spool_bytes,'$.resource_id')) IN ('NULL','STRING')
                 AND JSON_VALUE(v_spool_bytes,'$.schema')='palimpsest.native-effect-receipt.v1'
                 AND BINARY JSON_VALUE(v_spool_bytes,'$.installation')=BINARY v_installation
                 AND BINARY JSON_VALUE(v_spool_bytes,'$.environment')=BINARY p_environment
                 AND BINARY JSON_VALUE(v_spool_bytes,'$.operation')=BINARY p_operation
                 AND JSON_VALUE(v_spool_bytes,'$.fence')=p_fence
                 AND JSON_VALUE(v_spool_bytes,'$.effect')=v_seq
                 AND BINARY JSON_VALUE(v_spool_bytes,'$.controller')=BINARY p_controller
                 AND BINARY JSON_VALUE(v_spool_bytes,'$.binding_digest')=BINARY v_binding
                 AND (BINARY JSON_VALUE(v_spool_bytes,'$.resource_id') <=> BINARY v_provider)
                 AND (JSON_VALUE(v_spool_bytes,'$.provider_request_id') IS NULL OR
                     JSON_VALUE(v_spool_bytes,'$.provider_request_id') REGEXP BINARY '^(req-)?{UUID_PATTERN[1:]}')
                 AND JSON_TYPE(JSON_EXTRACT(v_spool_bytes,'$.observed_us'))='INTEGER'
                 AND JSON_VALUE(v_spool_bytes,'$.observed_us')>0
                 AND (JSON_VALUE(v_spool_bytes,'$.response_class') IN ('assigned','confirmed')
                        AND v_state IN ('confirmed','absent')
                      OR JSON_VALUE(v_spool_bytes,'$.response_class')='absent' AND v_state='absent')
                 AND (JSON_VALUE(v_spool_bytes,'$.response_class')<>'assigned' OR v_provider IS NOT NULL), FALSE) THEN
                SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native spool does not match the reviewed SQL intent';
            END IF;
            SET v_spool=CONCAT('sha256:',SHA2(v_spool_bytes,256));
        END IF;
        UPDATE palimpsest_native_effects SET state=v_state,provider_id=v_provider,receipt_digest=v_readback
            WHERE operation_id=p_operation AND effect_seq=v_seq;
        SET v_effect_evidence=JSON_ARRAY_APPEND(v_effect_evidence,'$',JSON_OBJECT(
            'sequence',CAST(v_seq AS UNSIGNED),'one_shot_key',v_key,'binding_digest',v_binding,
            'before',v_previous,'after',v_state,
            'provider_id',v_provider,'outcome_evidence',v_readback,'spool_receipt',v_spool));
        SET v_index=v_index+1;
    END WHILE;
    SET v_index=0;
    WHILE v_index<JSON_LENGTH(p_resources) DO
        SET v_item=JSON_EXTRACT(p_resources,CONCAT('$[',v_index,']'));
        IF JSON_TYPE(v_item)<>'OBJECT'
            OR JSON_LENGTH(v_item)<>7+JSON_CONTAINS_PATH(v_item,'one','$.ceph_key_digest')
            OR NOT JSON_CONTAINS_PATH(v_item,'all','$.kind','$.role','$.incarnation','$.binding_digest',
                '$.state','$.provider_id','$.outcome_evidence')
            OR COALESCE(JSON_TYPE(JSON_EXTRACT(v_item,'$.incarnation')),'')<>'INTEGER' THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native resource reconciliation shape';
        END IF;
        SET v_resource_kind=JSON_VALUE(v_item,'$.kind'),v_role=JSON_VALUE(v_item,'$.role'),
            v_incarnation=JSON_VALUE(v_item,'$.incarnation'),v_binding=JSON_VALUE(v_item,'$.binding_digest'),
            v_state=JSON_VALUE(v_item,'$.state'),v_provider=JSON_VALUE(v_item,'$.provider_id'),
            v_readback=JSON_VALUE(v_item,'$.outcome_evidence'),v_previous=NULL,v_resource_evidence_json=NULL,
            v_ceph_key=JSON_VALUE(v_item,'$.ceph_key_digest');
        IF v_resource_kind IS NULL OR v_resource_kind NOT REGEXP BINARY '^[a-z][a-z0-9_-]{{0,31}}$'
            OR v_role IS NULL OR v_role NOT REGEXP BINARY '^[a-zA-Z0-9][a-zA-Z0-9:_.-]{{0,70}}$'
            OR v_incarnation IS NULL OR v_binding IS NULL OR v_binding NOT REGEXP BINARY '{SHA256_PATTERN}'
            OR v_state IS NULL OR v_state NOT IN ('confirmed','absent')
            OR v_readback IS NULL OR v_readback NOT REGEXP BINARY '{SHA256_PATTERN}'
            OR (v_provider IS NOT NULL AND v_provider NOT REGEXP BINARY '^[a-zA-Z0-9][a-zA-Z0-9:_.-]{{0,127}}$')
            OR (v_state='confirmed' AND v_provider IS NULL)
            OR (JSON_CONTAINS_PATH(v_item,'one','$.ceph_key_digest') AND NOT COALESCE(
                v_state='confirmed' AND v_resource_kind='access_rules' AND v_ceph_key REGEXP BINARY '^[0-9a-f]{{64}}$'
                AND CHAR_LENGTH(JSON_VALUE(v_item,'$.ceph_key_digest'))=64,FALSE)) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='invalid native resource reconciliation evidence';
        END IF;
        SELECT state,evidence_json INTO v_previous,v_resource_evidence_json FROM palimpsest_native_resources
            WHERE environment_id=p_environment AND run_id=v_run AND kind=v_resource_kind AND role=v_role
            AND incarnation=v_incarnation AND binding_digest=v_binding AND (state<>'absent' OR v_state='absent')
            AND (provider_id <=> v_provider OR (provider_id IS NULL AND state<>'absent')) FOR UPDATE;
        IF v_previous IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='resource does not match the reviewed native ownership';
        END IF;
        IF v_ceph_key IS NOT NULL AND NOT COALESCE(
            JSON_VALUE(v_resource_evidence_json,'$.provider')='ceph-namespace-v1'
            AND JSON_VALUE(v_resource_evidence_json,'$.project_id')=p_project
            AND JSON_VALUE(v_resource_evidence_json,'$.run_role')=v_run
            AND JSON_VALUE(v_resource_evidence_json,'$.id')=v_provider
            AND (JSON_VALUE(v_resource_evidence_json,'$.key_digest') IS NULL
                 OR JSON_VALUE(v_resource_evidence_json,'$.key_digest')=v_ceph_key),FALSE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native Ceph evidence differs from the original ownership binding';
        END IF;
        UPDATE palimpsest_native_resources SET state=v_state,provider_id=v_provider,
            evidence_json=CASE WHEN v_ceph_key IS NOT NULL THEN JSON_SET(evidence_json,
                    '$.status','confirmed','$.key_digest',v_ceph_key,'$.command_pending',JSON_EXTRACT('false','$'))
                WHEN v_state='confirmed' AND kind IN
                    ('access_rules','native_servers','native_images','native_ports','native_volumes','native_ssh_keys')
                    AND JSON_VALUE(evidence_json,'$.project_id')=p_project
                    AND (JSON_VALUE(evidence_json,'$.id') IS NULL OR JSON_VALUE(evidence_json,'$.id')=v_provider)
                THEN JSON_SET(evidence_json,'$.id',v_provider,'$.status','confirmed')
                ELSE evidence_json END
            WHERE environment_id=p_environment AND run_id=v_run AND kind=v_resource_kind
                AND role=v_role AND incarnation=v_incarnation;
        SET v_resource_evidence=JSON_ARRAY_APPEND(v_resource_evidence,'$',JSON_OBJECT(
            'kind',v_resource_kind,'role',v_role,'incarnation',CAST(v_incarnation AS UNSIGNED),'binding_digest',v_binding,
            'before',v_previous,'after',v_state,'provider_id',v_provider,'outcome_evidence',v_readback));
        IF v_ceph_key IS NOT NULL THEN
            SET v_resource_evidence=JSON_SET(v_resource_evidence,CONCAT('$[',v_index,'].ceph_key_digest'),v_ceph_key);
        END IF;
        SET v_index=v_index+1;
    END WHILE;
    SET v_evidence=JSON_OBJECT('schema','palimpsest.native-hold-review.v1','request_digest',v_request,
        'operation',p_operation,'fence',CAST(p_fence AS UNSIGNED),'owner',p_owner,'controller',p_controller,
        'instance',v_instance,'run',v_run,'intent',v_intent,'resume_request',v_resume,
        'before',JSON_OBJECT('environment',v_env_before,'operation',v_phase,'instance',v_before,
            'server',v_server,'staged',v_staged),
        'after',JSON_OBJECT('environment',IF(p_terminal IS NULL,'held','ready'),
            'operation',IF(p_terminal IS NULL,'held','settled'),'instance',COALESCE(p_terminal,'held'),
            'server',IF(p_terminal IS NULL,v_server,p_resource),
            'error_code',IF(p_terminal IS NULL,'native_operation_held',p_error),'journal',v_journal),
        'conclusion',CASE WHEN p_no_call THEN 'no-dispatch' WHEN p_terminal IS NULL THEN 'hold-retained'
            ELSE 'exact-reconciliation' END,
        'process_termination',p_termination,'review_evidence',p_review,'minimum_retention_days',90,
        'effects',JSON_QUERY(v_effect_evidence,'$'),'resources',JSON_QUERY(v_resource_evidence,'$'));
    SET v_review=CONCAT('sha256:',SHA2(CONCAT(v_installation,p_environment,p_receipt,v_actor,v_evidence),256));
    IF p_terminal IS NULL THEN
        UPDATE palimpsest_native_instances SET status='held',error_code='native_operation_held',updated_at=UTC_TIMESTAMP(6)
            WHERE id=v_instance;
        UPDATE palimpsest_native_operations SET phase='held' WHERE id=p_operation;
        UPDATE palimpsest_native_environments SET state='held' WHERE environment_id=p_environment;
    ELSE
        {VALIDATE_TERMINAL}
        {PUBLISH_TERMINAL}
    END IF;
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us)
        VALUES (p_receipt,v_installation,p_environment,v_actor,'reconcile-hold',v_review,v_evidence,v_now);
    SELECT v_review AS receipt_digest;
END
"""


async def install_hold_release(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("HOLD release requires the dedicated native database")
    definer = f"'{NATIVE_INNER_DEFINER}'@'%'"
    permissions = {
        "state_schema": "SELECT (singleton, installation_id, schema_version, writer_protocol, custody_mode, "
        "activation_receipt, revision), UPDATE (revision)",
        "admin_receipts": "SELECT (receipt_id, actor, evidence_json, receipt_digest, installation_id, environment_id, "
        "action), INSERT",
        "environments": "SELECT (environment_id, operation_id, fence, state, revision), "
        "UPDATE (operation_id, state, revision)",
        "operations": "SELECT (id, instance_id, grant_id, environment_id, fence, phase, action, settlement_digest, "
        "intent_digest, resume_request_id, owner_nonce, controller_id, user_id, project_id), "
        "UPDATE (phase, settlement_json, settlement_digest, receipt_digest)",
        "instances": "SELECT (id, run_id, environment_id, project_id, created_by, grant_id, historical, status, "
        "server_id, sql_journal_json), UPDATE (status, server_id, error_code, updated_at)",
        "grant_usage": "SELECT (environment_id, grant_id, revision), UPDATE (revision)",
        "effects": "SELECT (operation_id, effect_seq, one_shot_key, binding_digest, state, action, provider_id, "
        "receipt_digest), UPDATE (state, provider_id, receipt_digest)",
        "resources": "SELECT (environment_id, run_id, kind, role, incarnation, binding_digest, state, provider_id, "
        "evidence_json), UPDATE (state, provider_id, evidence_json)",
        "resume_requests": "SELECT (project_id, instance_id, request_id, terminal_status, terminal_receipt_digest), "
        "UPDATE (terminal_status, terminal_receipt_digest)",
    }
    for suffix, privilege in permissions.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {definer}"))
    await ddl.execute(text(f"CREATE ROLE IF NOT EXISTS {OPERATOR_ROLE}"))
    await ddl.execute(text(_RELEASE))
    procedure = f"{NATIVE_DATABASE}.palimpsest_native_reconcile_hold"
    for principal in (definer, OPERATOR_ROLE):
        await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {procedure} TO {principal}"))


_EFFECT_RECEIPT_FIELDS = {field.name for field in fields(EffectReceipt)}


def _read_spool(spool: ReceiptSpool | None, operation: str, fence: int, effects: list[dict]) -> list[dict]:
    if not any(effect.get("spool_receipt") is not None for effect in effects):
        return effects
    try:
        if spool is None or re.fullmatch(UUID_PATTERN, operation) is None or type(fence) is not int or fence < 1:
            raise ValueError
        result = []
        with private_directory(spool.directory) as held:
            spool.mount.verify(spool.directory, held)
            for effect in effects:
                claimed = effect.get("spool_receipt")
                if claimed is None:
                    result.append(effect)
                    continue
                seq = effect.get("sequence")
                if type(seq) is not int or not 1 <= seq < 2**31 or re.fullmatch(SHA256_PATTERN, claimed) is None:
                    raise ValueError
                data = read_private_at(held, f"{operation}-{fence}-{seq}.json", maximum=2048)
                raw = json.loads(data)
                if (
                    not isinstance(raw, dict)
                    or raw.keys() != _EFFECT_RECEIPT_FIELDS | {"schema", "observed_us"}
                    or type(raw["observed_us"]) is not int
                    or raw["schema"] != "palimpsest.native-effect-receipt.v1"
                    or not 1 <= raw["observed_us"] < 2**63
                    or canonical_json(raw) + b"\n" != data
                    or "sha256:" + hashlib.sha256(data).hexdigest() != claimed
                ):
                    raise ValueError
                candidate = EffectReceipt(**{key: raw[key] for key in _EFFECT_RECEIPT_FIELDS})
                candidate.encode()  # Validate the writer's exact field allowlist, including nullable IDs.
                result.append({**effect, "spool_receipt": data.decode("ascii")})
            spool.mount.verify(spool.directory, held)
        return result
    except (OSError, CloudEnvError, NativeEvidenceError, TypeError, ValueError, RecursionError):
        raise NativeStateError("native spool receipt unavailable or differs from reviewed bytes; HOLD") from None


async def reconcile_hold(
    engine: AsyncEngine,
    environment: str,
    operation: str,
    fence: int,
    receipt: str,
    termination: str,
    review: str,
    effects: list[dict],
    outcome: TerminalOutcome | None,
    *,
    resources: list[dict],
    spool: ReceiptSpool | None = None,
    no_call: bool = False,
) -> str:
    """Apply exact reviewed evidence. Optional spool bytes never substitute for fresh readback."""
    effects = _read_spool(spool, operation, fence, effects)

    async def execute(conn: AsyncConnection) -> str:
        return (
            await conn.execute(
                text(
                    "CALL palimpsest_native_reconcile_hold(:env, :op, :fence, :receipt, :termination, :review, "
                    ":no_call, :status, :server, :error, :journal, :effects, :resources)"
                ),
                {
                    "env": environment,
                    "op": operation,
                    "fence": fence,
                    "receipt": receipt,
                    "termination": termination,
                    "review": review,
                    "no_call": no_call,
                    "status": outcome.status if outcome is not None else None,
                    "server": outcome.server_id if outcome is not None else None,
                    "error": outcome.error_code if outcome is not None else None,
                    "journal": outcome.evidence_digest if outcome is not None else None,
                    "effects": json.dumps(effects, sort_keys=True, separators=(",", ":"), allow_nan=False),
                    "resources": json.dumps(resources, sort_keys=True, separators=(",", ":"), allow_nan=False),
                },
            )
        ).scalar_one()

    return await acknowledged_transaction(engine, execute)


async def release_no_call_hold(
    engine: AsyncEngine, environment: str, operation: str, fence: int, receipt: str, termination: str, review: str
) -> str:
    return await reconcile_hold(
        engine,
        environment,
        operation,
        fence,
        receipt,
        termination,
        review,
        [],
        TerminalOutcome("deleted", error_code="native_no_dispatch"),
        resources=[],
        no_call=True,
    )
