"""Versioned recovery evidence derived by MariaDB, never supplied by a grant writer."""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_ADMIN,
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import canonical_json, digest

RECOVERY_VERSION = "sql-recovery-v1"
RECOVERY_SNAPSHOT = "palimpsest_native_recovery_snapshot"
_COUNTERS = ("access_rules", "cpu_servers", "gpu_seconds", "gpu_servers", "images", "ports", "volumes")
_HASH = "^sha256:[0-9a-f]{64}$"


def legacy_recovery_projection(state: dict) -> dict:
    """Normalize already verified handoff rows, retaining the original sequence."""
    native = state["native"]
    failed = {
        run: entry
        for run, entry in native.get("runs", {}).items()
        if entry.get("outcome") != "success" or entry.get("budget_exceeded")
    }
    history, absence, rules = [], [], {run: set() for run in failed}
    try:
        for seq, event in enumerate(state.get("history", []), start=1):
            run = event.get("role")
            if run not in failed:
                continue
            kind, resource = event["kind"], event["resource"]
            identity = resource["id"]
            if type(event["absent_at"]) not in (int, float):
                raise ValueError
            facts = {"id": identity}
            if kind in {"native_servers", "native_volumes", "native_ports", "native_images", "access_rules"}:
                _uuid(identity)
                if kind == "access_rules":
                    if resource.get("provider") not in (None, "manila"):
                        raise ValueError
                    facts.update(share_id=_uuid(resource["share_id"]), access_to=resource["access_to"])
                    if not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", facts["access_to"]):
                        raise ValueError
            elif kind == "native_ssh_keys":
                line = resource["line"]
                if (
                    identity != run
                    or not re.fullmatch(r"[\x20-\x7e]{1,4096}", line)
                    or not re.search(r" ssh-ed25519 [A-Za-z0-9+/=]+ .*palimpsest-native-" + re.escape(run) + r"$", line)
                ):
                    raise ValueError
                facts.update(line=line, worker_id=_uuid(resource["worker_id"]))
            else:
                raise ValueError
            instant = Decimal(str(event["absent_at"])) * 1_000_000
            if not instant.is_finite() or not 0 < instant <= 2**53 - 1:
                raise ValueError
            ownership = digest(
                {field: resource.get(field) for field in ("project_id", "owned", "server_id", "metadata")} | facts
            )
            absent_us = int(instant)
            receipt = digest([RECOVERY_VERSION, "legacy-absence", seq, run, kind, identity, ownership, absent_us])
            history.append(["legacy", seq, run, run, kind, identity, ownership, receipt, absent_us])
            absence.append({"run_id": run, "kind": kind, "provider_id": identity, "evidence": facts})
            rules[run].add((kind, identity))
        runs = {}
        for run, entry in failed.items():
            if (
                not re.fullmatch(r"native-[0-9a-f]{32}", run)
                or entry.get("status") != "cleaned"
                or (
                    entry.get("nova_post_unix") is not None
                    and ("native_servers", entry.get("server_id")) not in rules[run]
                )
            ):
                raise ValueError
            facts = {
                field: entry.get(field)
                for field in (
                    "grant_id",
                    "phase",
                    "source_digest",
                    "source_project_id",
                    "package_sha256",
                    "server_id",
                    "flavor_id",
                    "keep",
                    "boot_gib",
                    "allocation_seconds",
                    "outcome",
                    "budget_exceeded",
                )
            }
            runs[run] = digest([RECOVERY_VERSION, "legacy-run", run, facts])
        return {"runs": runs, "history_json": canonical_json(history).decode(), "absence": absence}
    except (AttributeError, InvalidOperation, KeyError, TypeError, ValueError):
        raise NativeStateError("legacy recovery evidence is incomplete; HOLD") from None


def _uuid(value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
        raise ValueError
    return value


# A historical usage vector is immutable. New charges come from unique debits,
# not inherited cumulative vectors. The max of observed vectors protects floors
# from older writers even if their debit journal is incomplete.
def recovery_floor_sql(environment: str) -> str:
    pairs = []
    for key in _COUNTERS:

        def sum_column(data: str, table: str, condition: str = "", *, key=key) -> str:
            return (
                f"(SELECT COALESCE(SUM(CAST(JSON_VALUE({data}, '$.{key}') AS UNSIGNED)),0) "
                f"FROM palimpsest_native_{table} WHERE environment_id={environment}{condition})"
            )

        historical = sum_column("usage_json", "grant_usage", " AND state='historical'")
        new = sum_column("charge_json", "grant_debits")
        observed = (
            f"(SELECT COALESCE(MAX(CAST(JSON_VALUE(usage_json, '$.{key}') AS UNSIGNED)),0) "
            f"FROM palimpsest_native_grant_usage WHERE environment_id={environment})"
        )
        pairs.append(f"'{key}',GREATEST({historical}+{new},{observed})")
    return f"JSON_OBJECT({','.join(pairs)})"


_DISPLACED = """
SELECT c.receipt_digest FROM palimpsest_native_admin_receipts c
JOIN palimpsest_native_operations later ON later.id=c.receipt_id AND later.intent_digest=c.receipt_digest
WHERE c.environment_id=p_environment AND c.action='claim-cleanup'
  AND later.environment_id=p_environment AND later.instance_id=v_instance AND later.fence>o.fence
  AND later.action='cleanup' AND later.phase='settled' AND later.receipt_digest IS NOT NULL
  AND JSON_VALUE(later.settlement_json,'$.status') IN ('deleted','error')
  AND JSON_VALUE(c.evidence_json,'$.schema')='palimpsest.native-cleanup-claim.v1'
  AND JSON_VALUE(c.evidence_json,'$.old_operation')=o.id
  AND JSON_VALUE(c.evidence_json,'$.old_fence')=o.fence
  AND JSON_VALUE(c.evidence_json,'$.operation')=later.id
  AND JSON_VALUE(c.evidence_json,'$.fence')=later.fence
  AND JSON_VALUE(c.evidence_json,'$.instance')=v_instance
  AND JSON_VALUE(c.evidence_json,'$.run')=v_run
"""


def _snapshot(definer: str) -> str:
    # All hashed bytes below are compact arrays of fixed types. JSON_QUOTE
    # escapes individual strings only; JSON object rendering never enters a hash.
    return f"""
CREATE DEFINER={definer} PROCEDURE {RECOVERY_SNAPSHOT}(
    IN p_environment CHAR(36), IN p_generation VARCHAR(64), OUT o_proof LONGTEXT CHARACTER SET utf8mb4
) SQL SECURITY DEFINER READS SQL DATA
snapshot: BEGIN
    DECLARE v_done BOOLEAN DEFAULT FALSE;
    DECLARE v_preparation CHAR(71);
    DECLARE v_preparation_json LONGTEXT CHARACTER SET utf8mb4;
    DECLARE v_import LONGTEXT CHARACTER SET utf8mb4;
    DECLARE v_import_id CHAR(36);
    DECLARE v_history LONGTEXT CHARACTER SET utf8mb4 DEFAULT '';
    DECLARE v_runs LONGTEXT CHARACTER SET utf8mb4 DEFAULT '{{}}';
    DECLARE v_run VARCHAR(71);
    DECLARE v_instance CHAR(36);
    DECLARE v_operation CHAR(36);
    DECLARE v_fence BIGINT UNSIGNED;
    DECLARE v_terminal CHAR(71);
    DECLARE v_intent CHAR(71);
    DECLARE v_run_bytes LONGTEXT CHARACTER SET utf8mb4;
    DECLARE v_row LONGTEXT CHARACTER SET utf8mb4;
    DECLARE failed CURSOR FOR
        SELECT i.run_id, i.id FROM palimpsest_native_instances i
        WHERE i.environment_id=p_environment AND NOT i.historical AND
            i.status IN ('deleted','error') AND
            (i.status='error' OR JSON_EXTRACT(i.sql_journal_json,'$.run.budget_exceeded')='true'
             OR EXISTS (SELECT 1 FROM palimpsest_native_operations o WHERE o.instance_id=i.id AND
                        (o.phase='held' OR (o.phase='settled' AND
                         (JSON_VALUE(o.settlement_json,'$.status')='error'
                             OR JSON_VALUE(o.settlement_json,'$.error_code') IS NOT NULL)))))
        ORDER BY BINARY i.run_id;
    DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done=TRUE;
    SET o_proof=NULL;
    SELECT p.preparation_digest, CONCAT('["{RECOVERY_VERSION}","preparation",',
        JSON_QUOTE(e.environment_id),',',JSON_QUOTE(p.generation),',',JSON_QUOTE(e.deployment_id),',',
        JSON_QUOTE(e.project_id),',',JSON_QUOTE(e.user_id),',',JSON_QUOTE(e.worker_id),',',JSON_QUOTE(e.share_id),',',
        JSON_QUOTE(p.credential_generation),',',JSON_QUOTE(p.preparation_digest),',',
        COALESCE(JSON_QUOTE(p.predecessor_digest),'null'),',',p.created_us,']')
        INTO v_preparation,v_preparation_json
        FROM palimpsest_native_preparations p JOIN palimpsest_native_environments e USING (environment_id)
        WHERE p.environment_id=p_environment AND p.generation=p_generation;
    IF v_preparation IS NULL OR v_preparation NOT REGEXP BINARY '{_HASH}' THEN
        LEAVE snapshot;
    END IF;
    SELECT receipt_id,JSON_EXTRACT(evidence_json,'$.sql_recovery') INTO v_import_id,v_import
        FROM palimpsest_native_admin_receipts WHERE environment_id=p_environment AND action='reserve-handoff';
    IF v_import_id IS NOT NULL THEN
        IF NOT (JSON_TYPE(JSON_EXTRACT(v_import,'$.runs')) <=> 'OBJECT') OR
           NOT (JSON_TYPE(JSON_EXTRACT(v_import,'$.history_json')) <=> 'STRING') THEN
            LEAVE snapshot;
        END IF;
        SET v_runs=JSON_EXTRACT(v_import,'$.runs'), v_history=JSON_VALUE(v_import,'$.history_json');
        IF NOT JSON_VALID(v_history) OR JSON_TYPE(v_history)<>'ARRAY' THEN
            LEAVE snapshot;
        END IF;
        SET v_history=SUBSTRING(v_history,2,CHAR_LENGTH(v_history)-2);
    END IF;
    SET v_done=FALSE;
    OPEN failed;
    failed_runs: LOOP
        FETCH failed INTO v_run,v_instance;
        IF v_done THEN LEAVE failed_runs; END IF;
        IF v_run NOT REGEXP BINARY '^native-[0-9a-f]{{32}}$'
           OR JSON_CONTAINS_PATH(v_runs,'one',CONCAT('$."',v_run,'"'))
           OR NOT EXISTS (SELECT 1 FROM palimpsest_native_instances WHERE id=v_instance
                           AND status IN ('deleted','error') AND server_id IS NULL)
           OR EXISTS (SELECT 1 FROM palimpsest_native_resources WHERE run_id=v_run AND state<>'absent')
           OR EXISTS (SELECT 1 FROM palimpsest_native_operations o WHERE o.instance_id=v_instance
                      AND o.phase<>'settled' AND NOT (o.phase='held' AND EXISTS ({_DISPLACED})))
           OR EXISTS (SELECT 1 FROM palimpsest_native_operations o WHERE o.instance_id=v_instance AND o.phase='settled'
                       AND (o.settlement_json IS NULL OR NOT (o.settlement_digest <=> o.receipt_digest)
                            OR NOT (BINARY o.receipt_digest <=> CONCAT('sha256:',SHA2(o.settlement_json,256)))))
           OR EXISTS (SELECT 1 FROM palimpsest_native_effects x JOIN palimpsest_native_operations o ON o.id=x.operation_id
                      WHERE o.instance_id=v_instance AND (x.state IN ('armed','uncertain') OR x.receipt_digest IS NULL)
                        AND NOT (o.phase='held' AND EXISTS ({_DISPLACED}))) THEN
            LEAVE snapshot;
        END IF;
        SET v_operation=NULL;
        SELECT id,fence,receipt_digest,intent_digest INTO v_operation,v_fence,v_terminal,v_intent
            FROM palimpsest_native_operations WHERE instance_id=v_instance AND environment_id=p_environment
            ORDER BY fence DESC LIMIT 1;
        IF v_operation IS NULL OR v_terminal IS NULL OR v_terminal NOT REGEXP BINARY '{_HASH}'
           OR v_intent NOT REGEXP BINARY '{_HASH}' THEN
            LEAVE snapshot;
        END IF;
        SET v_run_bytes=CONCAT('["{RECOVERY_VERSION}","run",',JSON_QUOTE(v_run),',',JSON_QUOTE(v_instance),',[');
        BEGIN
            DECLARE v_end BOOLEAN DEFAULT FALSE;
            DECLARE operations CURSOR FOR
                SELECT CONCAT('[',o.fence,',',JSON_QUOTE(o.id),',',JSON_QUOTE(o.action),',',JSON_QUOTE(o.grant_id),',',
                    JSON_QUOTE(o.intent_digest),',',COALESCE(JSON_QUOTE(o.receipt_digest),'null'),',',
                    COALESCE(JSON_QUOTE(o.settlement_digest),'null'),',',
                    COALESCE(JSON_QUOTE(({_DISPLACED} LIMIT 1)),'null'),']')
                FROM palimpsest_native_operations o WHERE o.instance_id=v_instance AND o.environment_id=p_environment
                ORDER BY o.fence;
            DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_end=TRUE;
            OPEN operations;
            settled: LOOP
                FETCH operations INTO v_row;
                IF v_end THEN LEAVE settled; END IF;
                IF v_row IS NULL OR OCTET_LENGTH(v_run_bytes)>65536 THEN LEAVE snapshot; END IF;
                SET v_run_bytes=CONCAT(v_run_bytes,v_row,',');
            END LOOP;
            CLOSE operations;
        END;
        SET v_runs=JSON_SET(v_runs,CONCAT('$."',v_run,'"'),CONCAT('sha256:',SHA2(CONCAT(
            LEFT(v_run_bytes,CHAR_LENGTH(v_run_bytes)-1),']]'),256)));
    END LOOP;
    CLOSE failed;
    BEGIN
        DECLARE v_end BOOLEAN DEFAULT FALSE;
        DECLARE absence CURSOR FOR
            SELECT item FROM (
                SELECT o.fence f, 0 event_class, x.effect_seq seq, x.action kind, i.run_id role,
                    CONCAT('["effect",',o.fence,',',x.effect_seq,',',JSON_QUOTE(i.run_id),',',JSON_QUOTE(i.run_id),',',
                        JSON_QUOTE(x.action),',',COALESCE(JSON_QUOTE(x.provider_id),'null'),',',JSON_QUOTE(x.binding_digest),',',
                        JSON_QUOTE(x.receipt_digest),',',x.created_us,']') item
                FROM palimpsest_native_effects x JOIN palimpsest_native_operations o ON o.id=x.operation_id
                JOIN palimpsest_native_instances i ON i.id=o.instance_id
                WHERE o.environment_id=p_environment AND x.state='absent' AND NOT i.historical
                    AND JSON_CONTAINS_PATH(v_runs,'one',CONCAT('$."',i.run_id,'"'))
                UNION ALL
                SELECT o.fence, 1, r.incarnation, r.kind, r.role,
                    CONCAT('["resource",',o.fence,',',r.incarnation,',',JSON_QUOTE(r.run_id),',',JSON_QUOTE(r.role),',',
                        JSON_QUOTE(r.kind),',',COALESCE(JSON_QUOTE(r.provider_id),'null'),',',JSON_QUOTE(r.binding_digest),',',
                        JSON_QUOTE(o.receipt_digest),']')
                FROM palimpsest_native_resources r JOIN palimpsest_native_instances i ON i.run_id=r.run_id
                JOIN palimpsest_native_operations o ON o.instance_id=i.id AND o.environment_id=r.environment_id
                WHERE r.environment_id=p_environment AND NOT i.historical AND r.state='absent'
                    AND JSON_CONTAINS_PATH(v_runs,'one',CONCAT('$."',r.run_id,'"'))
                    AND o.fence=(SELECT MAX(prior.fence) FROM palimpsest_native_operations prior
                                  WHERE prior.instance_id=i.id AND prior.environment_id=r.environment_id)
            ) ordered_absence ORDER BY f,event_class,seq,BINARY kind,BINARY role;
        DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_end=TRUE;
        OPEN absence;
        events: LOOP
            FETCH absence INTO v_row;
            IF v_end THEN LEAVE events; END IF;
            IF v_row IS NULL OR OCTET_LENGTH(v_history)>1048576 THEN LEAVE snapshot; END IF;
            SET v_history=CONCAT(v_history,IF(v_history='','',','),v_row);
        END LOOP;
        CLOSE absence;
    END;
    SET o_proof=JSON_OBJECT('version','{RECOVERY_VERSION}',
        'preparation_sha256',CONCAT('sha256:',SHA2(v_preparation_json,256)),
        'history_sha256',CONCAT('sha256:',SHA2(CONCAT('["{RECOVERY_VERSION}","history",[',v_history,']]'),256)),
        'runs',JSON_EXTRACT(v_runs,'$'));
END
"""


async def install_recovery_routines(ddl: AsyncConnection, definer: str) -> None:
    """Called by the offline grant installer using the locked routine definer."""
    for table, columns in {
        "environments": "environment_id, preparation_generation, deployment_id, project_id, user_id, worker_id, share_id, revision",
        "preparations": "environment_id, generation, credential_generation, preparation_digest, predecessor_digest, created_us",
        "instances": "id, run_id, environment_id, historical, status, server_id, sql_journal_json",
        "operations": "id, instance_id, environment_id, grant_id, action, fence, phase, intent_digest, receipt_digest, settlement_digest, settlement_json",
        "effects": "operation_id, effect_seq, action, state, provider_id, binding_digest, receipt_digest, created_us",
        "resources": "environment_id, run_id, kind, role, incarnation, provider_id, state, binding_digest",
        "admin_receipts": "receipt_id, environment_id, installation_id, action, receipt_digest, evidence_json",
        "grant_debits": "environment_id, charge_json",
    }.items():
        await ddl.execute(text(f"GRANT SELECT ({columns}) ON {NATIVE_DATABASE}.palimpsest_native_{table} TO {definer}"))
    await ddl.execute(text(_snapshot(definer)))
    await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.{RECOVERY_SNAPSHOT} TO {definer}"))
    await ddl.execute(
        text(f"""
CREATE DEFINER={definer} PROCEDURE palimpsest_native_recovery_digests(IN p_environment CHAR(36))
SQL SECURITY DEFINER READS SQL DATA
BEGIN
    DECLARE v_generation VARCHAR(64);
    DECLARE v_revision BIGINT UNSIGNED;
    DECLARE v_proof LONGTEXT CHARACTER SET utf8mb4;
    SELECT e.preparation_generation,e.revision INTO v_generation,v_revision
        FROM palimpsest_native_environments e JOIN palimpsest_native_state_schema s ON s.singleton=1
        WHERE environment_id=p_environment AND s.schema_version={NATIVE_SCHEMA_VERSION}
            AND s.writer_protocol={NATIVE_SCHEMA_VERSION};
    IF v_generation IS NOT NULL THEN
        CALL {RECOVERY_SNAPSHOT}(p_environment,v_generation,v_proof);
    END IF;
    IF v_proof IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native recovery evidence is incomplete';
    END IF;
    SELECT v_generation,v_revision,v_proof;
END
""")
    )
    await ddl.execute(
        text(
            f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.palimpsest_native_recovery_digests "
            f"TO {definer}, '{NATIVE_ADMIN}'@'%'"
        )
    )
    await ddl.execute(
        text(f"""
CREATE DEFINER={definer} PROCEDURE palimpsest_native_recovery_legacy_absence(IN p_environment CHAR(36))
SQL SECURITY DEFINER READS SQL DATA
BEGIN
    DECLARE v_absence LONGTEXT CHARACTER SET utf8mb4 DEFAULT '[]';
    SELECT JSON_EXTRACT(r.evidence_json,'$.sql_recovery.absence') INTO v_absence
        FROM palimpsest_native_admin_receipts r JOIN palimpsest_native_state_schema s USING (installation_id)
        WHERE r.environment_id=p_environment AND r.action='complete-handoff' AND s.singleton=1
            AND s.schema_version={NATIVE_SCHEMA_VERSION} AND s.writer_protocol={NATIVE_SCHEMA_VERSION};
    IF NOT (JSON_TYPE(v_absence) <=> 'ARRAY') THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='native historical absence evidence is incomplete';
    END IF;
    SELECT v_absence;
END
""")
    )
    await ddl.execute(
        text(
            f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.palimpsest_native_recovery_legacy_absence "
            f"TO {definer}, '{NATIVE_API}'@'%'"
        )
    )


async def recovery_digests(engine: AsyncEngine, environment_id: str) -> dict:
    """Return only scope, ledger revision and digests from a causal consistent snapshot."""
    try:
        async with engine.connect() as conn:
            await require_mariadb(conn)
            await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
            await conn.execute(text("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY"))
            row = (
                await conn.execute(
                    text("CALL palimpsest_native_recovery_digests(:environment)"), {"environment": environment_id}
                )
            ).one()
        generation, revision, proof = row
        return {
            "environment": environment_id,
            "preparation_generation": generation,
            "revision": revision,
            **json.loads(proof),
        }
    except (DBAPIError, ValueError):
        raise NativeStateError("native recovery evidence is unavailable; HOLD") from None


async def legacy_absence(connection: AsyncConnection, environment_id: str) -> list[dict]:
    """Read only the exact public resource identities needed for provider absence checks."""
    try:
        result = await connection.scalar(
            text("CALL palimpsest_native_recovery_legacy_absence(:environment)"), {"environment": environment_id}
        )
        return json.loads(result)
    except (DBAPIError, ValueError, TypeError):
        raise NativeStateError("native historical absence evidence is unavailable; HOLD") from None
