"""Checkpoint bounded run evidence and individual resource incarnations under the executor fence."""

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
from palimpsest_hub.services.native_state_effects import ExecutorFence
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER

_ROUTINE = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_save_run(
    IN p_environment CHAR(36), IN p_operation CHAR(36), IN p_fence BIGINT UNSIGNED,
    IN p_owner CHAR(36), IN p_controller VARCHAR(64), IN p_actor CHAR(32), IN p_project CHAR(32),
    IN p_run VARCHAR(71), IN p_journal LONGTEXT CHARACTER SET ascii, IN p_nonce LONGTEXT CHARACTER SET ascii,
    IN p_kind VARCHAR(32), IN p_state VARCHAR(16), IN p_resource VARCHAR(128), IN p_evidence LONGTEXT CHARACTER SET ascii
) SQL SECURITY DEFINER MODIFIES SQL DATA
BEGIN
    DECLARE v_installation CHAR(36);
    DECLARE v_epoch BIGINT UNSIGNED;
    DECLARE v_instance CHAR(36);
    DECLARE v_grant VARCHAR(64);
    DECLARE v_kind VARCHAR(16);
    DECLARE v_server CHAR(36);
    DECLARE v_prior_state VARCHAR(16);
    DECLARE v_prior_resource VARCHAR(128);
    IF NOT COALESCE(p_run REGEXP '^native-[0-9a-f]{{32}}$' AND JSON_VALID(p_journal)
                AND JSON_TYPE(p_journal)='OBJECT' AND OCTET_LENGTH(p_journal)<=65536
                AND JSON_VALUE(p_journal,'$.phase') IN ('cpu','gpu')
                AND JSON_VALUE(p_journal,'$.allocation_deadline') > 0,FALSE)
       OR (p_nonce IS NOT NULL AND NOT COALESCE(JSON_VALID(p_nonce) AND JSON_TYPE(p_nonce)='OBJECT'
                AND OCTET_LENGTH(p_nonce)<512 AND JSON_LENGTH(p_nonce)=3 AND JSON_VALUE(p_nonce,'$.version')=1
                AND JSON_VALUE(p_nonce,'$.key_id') REGEXP '^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$'
                AND JSON_VALUE(p_nonce,'$.box') REGEXP '^[A-Za-z0-9+/]+={{0,2}}$',FALSE))
       OR (p_kind IS NOT NULL AND (p_kind NOT IN ('access_rules','native_servers','native_images',
                'native_ports','native_volumes','native_ssh_keys') OR NOT COALESCE(p_state IN
                ('planned','confirmed','retiring','absent','uncertain'),FALSE) OR NOT COALESCE(JSON_VALID(p_evidence)
                AND JSON_TYPE(p_evidence)='OBJECT' AND OCTET_LENGTH(p_evidence)<=8192,FALSE))) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native journal evidence is invalid';
    END IF;
    SELECT s.installation_id,s.journal_epoch INTO v_installation,v_epoch FROM palimpsest_native_state_schema s
        JOIN palimpsest_native_admin_receipts a ON a.installation_id=s.installation_id
            AND a.receipt_digest=s.activation_receipt AND a.action='activate'
        WHERE s.singleton=1 AND s.schema_version={NATIVE_SCHEMA_VERSION} AND s.writer_protocol={NATIVE_SCHEMA_VERSION}
            AND s.custody_mode='sql_active' FOR UPDATE;
    IF v_installation IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native schema is not active';
    END IF;
    UPDATE palimpsest_native_environments SET revision=revision+1
        WHERE environment_id=p_environment AND operation_id=p_operation AND fence=p_fence
            AND user_id=p_actor AND project_id=p_project AND state='owned';
    IF ROW_COUNT()<>1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale native journal fence';
    END IF;
    SELECT instance_id, grant_id, action INTO v_instance, v_grant, v_kind FROM palimpsest_native_operations
        WHERE id=p_operation AND environment_id=p_environment AND fence=p_fence AND owner_nonce=p_owner
          AND user_id=p_actor AND project_id=p_project AND controller_id=p_controller AND phase='executing' FOR UPDATE;
    IF v_instance IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='stale native journal owner';
    END IF;
    UPDATE palimpsest_native_grant_usage SET revision=revision+1 WHERE environment_id=p_environment AND grant_id=v_grant;
    IF ROW_COUNT()<>1 THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native journal grant gate is missing';
    END IF;
    UPDATE palimpsest_native_state_schema SET revision=revision+1 WHERE singleton=1;
    SET v_server=IF(v_kind='create',JSON_VALUE(p_journal,'$.server_id'),NULL);
    IF NOT EXISTS (SELECT 1 FROM palimpsest_native_instances WHERE id=v_instance AND run_id=p_run
                   AND (server_id IS NULL OR v_server IS NULL OR server_id=v_server)
                   AND JSON_VALUE(sql_journal_json,'$.journal_epoch')=JSON_VALUE(p_journal,'$.journal_epoch')
                   AND (p_nonce IS NULL OR BINARY protected_nonce=BINARY p_nonce OR
                        (protected_nonce IS NULL AND JSON_VALUE(p_journal,'$.journal_epoch')=v_epoch AND EXISTS (
                            SELECT 1 FROM palimpsest_native_journal_keys WHERE epoch=v_epoch AND cutoff IS NULL
                                AND key_id=JSON_VALUE(p_nonce,'$.key_id'))))
                   AND JSON_VALUE(sql_journal_json,'$.allocation_deadline')>=JSON_VALUE(p_journal,'$.allocation_deadline')
                   FOR UPDATE) OR (v_server IS NOT NULL AND NOT v_server REGEXP '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$') THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native journal changed immutable identity';
    END IF;
    UPDATE palimpsest_native_instances SET sql_journal_json=p_journal, server_id=COALESCE(server_id,v_server),
        protected_nonce=COALESCE(protected_nonce,p_nonce), updated_at=UTC_TIMESTAMP(6) WHERE id=v_instance;
    IF p_kind IS NOT NULL THEN
        SELECT state, provider_id INTO v_prior_state, v_prior_resource FROM palimpsest_native_resources
            WHERE environment_id=p_environment AND kind=p_kind AND role=p_run AND incarnation=1 FOR UPDATE;
        IF v_prior_state='absent' OR (v_prior_resource IS NOT NULL AND NOT (v_prior_resource <=> p_resource))
           OR (v_prior_state IS NULL AND p_state<>'planned') THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native resource changed immutable identity';
        END IF;
        IF v_prior_state IS NULL THEN
            INSERT INTO palimpsest_native_resources
                (environment_id,kind,role,incarnation,run_id,provider_id,state,binding_digest,evidence_json)
            VALUES (p_environment,p_kind,p_run,1,p_run,p_resource,p_state,
                    CONCAT('sha256:',SHA2(CONCAT(p_environment,'/',p_kind,'/',p_run),256)),p_evidence);
        ELSE
            UPDATE palimpsest_native_resources SET provider_id=p_resource,state=p_state,evidence_json=p_evidence
                WHERE environment_id=p_environment AND kind=p_kind AND role=p_run AND incarnation=1;
        END IF;
    END IF;
    SELECT p_operation;
END
"""


async def install_journal_routine(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("journal requires the dedicated native database")
    inner = f"'{NATIVE_INNER_DEFINER}'@'%'"
    for suffix, privilege in {
        "instances": "SELECT (run_id, server_id, protected_nonce, sql_journal_json), "
        "UPDATE (sql_journal_json, server_id, protected_nonce)",
        "resources": "SELECT (environment_id, kind, role, incarnation, provider_id, state), INSERT, "
        "UPDATE (provider_id, state, evidence_json)",
    }.items():
        await ddl.execute(text(f"GRANT {privilege} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {inner}"))
    await ddl.execute(text(_ROUTINE))
    routine = f"{NATIVE_DATABASE}.palimpsest_native_save_run"
    await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {routine} TO {inner}, '{NATIVE_API}'@'%'"))


async def save_run(
    engine: AsyncEngine,
    fence: ExecutorFence,
    run_id: str,
    journal: dict,
    nonce: dict | None,
    resource: tuple[str, str, str | None, dict] | None,
) -> str:
    kind, state, provider_id, evidence = resource or (None, None, None, None)
    values = {
        "environment": fence.environment,
        "operation": fence.operation,
        "fence": fence.fence,
        "owner": fence.owner,
        "controller": fence.controller,
        "actor": fence.actor,
        "project": fence.project,
        "run": run_id,
        "journal": canonical_json(journal).decode(),
        "nonce": None if nonce is None else canonical_json(nonce).decode(),
        "kind": kind,
        "state": state,
        "id": provider_id,
        "evidence": None if evidence is None else canonical_json(evidence).decode(),
    }

    async def execute(connection: AsyncConnection) -> None:
        identity = await connection.scalar(
            text(
                "CALL palimpsest_native_save_run(:environment,:operation,:fence,:owner,:controller,:actor,:project,"
                ":run,:journal,:nonce,:kind,:state,:id,:evidence)"
            ),
            values,
        )
        if identity != fence.operation:
            raise NativeStateError("native journal acknowledgement differs")

    await acknowledged_transaction(engine, execute)
    return digest(journal)
