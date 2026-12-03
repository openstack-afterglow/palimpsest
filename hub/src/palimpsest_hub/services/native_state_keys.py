"""Audited journal key epochs and exact ciphertext eligibility for retired keys."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from pathlib import Path
from uuid import UUID

from palimpsest_local.cloud_env import CloudEnvError
from palimpsest_local.native_material import IDENTIFIER, private_bytes
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NATIVE_SECRETS,
    NativeStateError,
    acknowledged_transaction,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import (
    JournalBinding,
    JournalCipher,
    JournalKey,
    NativeEvidenceError,
    canonical_json,
)
from palimpsest_hub.services.native_state_grants import NATIVE_INNER_DEFINER
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE, OPERATOR_USER

KEY_TABLES = {
    "journal_keys": """
        epoch BIGINT UNSIGNED PRIMARY KEY CHECK (epoch > 0), key_id VARCHAR(64) NOT NULL UNIQUE,
        cutoff BIGINT UNSIGNED, activated_receipt_id CHAR(36) NOT NULL, retirement_receipt_id CHAR(36),
        CHECK ((cutoff IS NULL AND retirement_receipt_id IS NULL)
            OR (cutoff IS NOT NULL AND cutoff > 0 AND retirement_receipt_id IS NOT NULL)),
        FOREIGN KEY (activated_receipt_id) REFERENCES palimpsest_native_admin_receipts (receipt_id),
        FOREIGN KEY (retirement_receipt_id) REFERENCES palimpsest_native_admin_receipts (receipt_id)
    """,
    "retired_ciphertexts": """
        epoch BIGINT UNSIGNED NOT NULL, instance_id CHAR(36) NOT NULL,
        purpose ENUM('command','correlation_nonce') NOT NULL, field_version BIGINT UNSIGNED NOT NULL,
        environment_id CHAR(36) NOT NULL, project_id CHAR(32) NOT NULL, run_id VARCHAR(71) NOT NULL,
        ciphertext_sha256 CHAR(64) NOT NULL,
        PRIMARY KEY (instance_id, purpose),
        FOREIGN KEY (epoch) REFERENCES palimpsest_native_journal_keys (epoch),
        FOREIGN KEY (instance_id) REFERENCES palimpsest_native_instances (id)
    """,
}

# Both v1 fields are write-once and use field version 1. The digest covers the
# exact MariaDB JSON bytes, not a reconstruction from parsed JSON.
_FIELD_VERSION = 1
_EPOCH_JSON = "JSON_VALUE(i.sql_journal_json,'$.journal_epoch')"
_PURPOSE_COLUMNS = {"command": "protected_command", "correlation_nonce": "protected_nonce"}


def _inventory_check(purpose: str, column: str) -> str:
    envelope = f"i.{column}"
    return f"""
        EXISTS (
            SELECT 1 FROM palimpsest_native_instances AS i
            LEFT JOIN palimpsest_native_journal_keys AS k ON k.epoch={_EPOCH_JSON}
            LEFT JOIN palimpsest_native_retired_ciphertexts AS r ON r.instance_id=i.id AND r.purpose='{purpose}'
            WHERE ({envelope} IS NULL AND r.instance_id IS NOT NULL)
              OR ({envelope} IS NOT NULL AND (
                i.historical OR i.environment_id IS NULL OR k.key_id IS NULL
                OR NOT (JSON_TYPE(JSON_EXTRACT(i.sql_journal_json,'$.journal_epoch')) <=> 'INTEGER')
                OR NOT (JSON_TYPE({envelope}) <=> 'OBJECT') OR JSON_LENGTH({envelope}) <> 3
                OR NOT (JSON_TYPE(JSON_EXTRACT({envelope},'$.version')) <=> 'INTEGER')
                OR NOT (JSON_VALUE({envelope},'$.version') <=> '1')
                OR NOT (BINARY JSON_VALUE({envelope},'$.key_id') <=> BINARY k.key_id)
                OR NOT (JSON_TYPE(JSON_EXTRACT({envelope},'$.box')) <=> 'STRING')
                OR NOT COALESCE(OCTET_LENGTH(JSON_VALUE({envelope},'$.box')) BETWEEN 40 AND 150000, FALSE)
                OR NOT COALESCE(JSON_VALUE({envelope},'$.box') REGEXP BINARY '^[A-Za-z0-9+/]+={{0,2}}$', FALSE)
                OR NOT COALESCE(OCTET_LENGTH(FROM_BASE64(JSON_VALUE({envelope},'$.box'))) >= 28, FALSE)
                OR (k.epoch=v_epoch AND r.instance_id IS NOT NULL)
                OR (k.epoch<>v_epoch AND (
                    r.instance_id IS NULL OR r.epoch<>k.epoch OR r.field_version<>{_FIELD_VERSION}
                    OR r.field_version>k.cutoff OR r.environment_id<>i.environment_id OR r.project_id<>i.project_id
                    OR r.run_id<>i.run_id OR BINARY r.ciphertext_sha256<>BINARY SHA2({envelope},256)))))
            FOR UPDATE
        )
    """


def _record_inventory(purpose: str, column: str) -> str:
    return f"""
        INSERT INTO palimpsest_native_retired_ciphertexts
            (epoch, instance_id, purpose, field_version, environment_id, project_id, run_id, ciphertext_sha256)
            SELECT v_epoch, i.id, '{purpose}', {_FIELD_VERSION}, i.environment_id, i.project_id, i.run_id, SHA2(i.{column},256)
            FROM palimpsest_native_instances AS i WHERE i.{column} IS NOT NULL AND {_EPOCH_JSON}=v_epoch FOR UPDATE;
        SET v_count = v_count + ROW_COUNT();
    """


_INVENTORY_CHECKS = " OR ".join(_inventory_check(purpose, column) for purpose, column in _PURPOSE_COLUMNS.items())
_RECORD_INVENTORY = "".join(_record_inventory(purpose, column) for purpose, column in _PURPOSE_COLUMNS.items())
_ROUTINE = f"""
CREATE DEFINER='{NATIVE_INNER_DEFINER}'@'%' PROCEDURE palimpsest_native_rotate_journal_key(
    IN p_installation CHAR(36), IN p_epoch BIGINT UNSIGNED, IN p_key VARCHAR(64),
    IN p_receipt CHAR(36), IN p_actor VARCHAR(128)
) SQL SECURITY DEFINER MODIFIES SQL DATA
operation: BEGIN
    DECLARE v_epoch BIGINT UNSIGNED;
    DECLARE v_next BIGINT UNSIGNED;
    DECLARE v_actor VARCHAR(128) DEFAULT SUBSTRING_INDEX(USER(), '@', 1);
    DECLARE v_mode VARCHAR(16);
    DECLARE v_previous VARCHAR(64);
    DECLARE v_count BIGINT UNSIGNED DEFAULT 0;
    DECLARE v_evidence LONGTEXT;
    DECLARE v_digest CHAR(71);
    IF NOT COALESCE(p_installation REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
        AND p_receipt REGEXP BINARY '^[0-9a-f]{{8}}(-[0-9a-f]{{4}}){{3}}-[0-9a-f]{{12}}$'
        AND p_key REGEXP BINARY '^[A-Za-z0-9][A-Za-z0-9_.-]{{0,63}}$'
        AND p_epoch BETWEEN 1 AND 9223372036854775806, FALSE)
        OR v_actor NOT REGEXP BINARY '^{OPERATOR_USER.pattern}$'
        OR (p_actor IS NOT NULL AND BINARY p_actor <> BINARY v_actor) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'invalid native journal key command or operator';
    END IF;
    SELECT journal_epoch, custody_mode INTO v_epoch, v_mode FROM palimpsest_native_state_schema
        WHERE singleton=1 AND installation_id=p_installation AND schema_version={NATIVE_SCHEMA_VERSION}
            AND writer_protocol={NATIVE_SCHEMA_VERSION} FOR UPDATE;
    IF v_epoch IS NULL THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal installation mismatch';
    END IF;
    -- Exact replay proves the committed receipt after an unknown acknowledgement;
    -- it never re-applies the transition, even after later rotations.
    IF EXISTS (SELECT 1 FROM palimpsest_native_admin_receipts WHERE receipt_id=p_receipt FOR UPDATE) THEN
        SELECT receipt_digest INTO v_digest FROM palimpsest_native_admin_receipts
            WHERE receipt_id=p_receipt AND installation_id=p_installation AND actor=v_actor
                AND action='journal-key-rotate' AND JSON_VALUE(evidence_json,'$.prior_epoch')=p_epoch
                AND BINARY JSON_VALUE(evidence_json,'$.active_key')=BINARY p_key FOR UPDATE;
        IF v_digest IS NULL THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal key receipt conflict';
        END IF;
        SELECT v_digest;
        LEAVE operation;
    END IF;
    IF v_epoch <> p_epoch OR EXISTS (SELECT 1 FROM palimpsest_native_journal_keys WHERE key_id=p_key FOR UPDATE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal key epoch or ID conflict';
    END IF;
    -- Every runtime writer gates on and increments this same installation row.
    -- These current locking reads cannot use an operator connection's stale snapshot.
    IF EXISTS (SELECT 1 FROM palimpsest_native_environments
               WHERE operation_id IS NOT NULL OR state IN ('owned','settling','held') FOR UPDATE)
        OR EXISTS (SELECT 1 FROM palimpsest_native_operations o WHERE o.phase <> 'settled'
            AND NOT (o.phase='held' AND EXISTS (
                SELECT 1 FROM palimpsest_native_admin_receipts c JOIN palimpsest_native_operations completed
                    ON completed.id=c.receipt_id AND completed.intent_digest=c.receipt_digest
                WHERE c.installation_id=p_installation AND c.environment_id=o.environment_id AND c.action='claim-cleanup'
                    AND JSON_VALUE(c.evidence_json,'$.old_operation')=o.id
                    AND JSON_VALUE(c.evidence_json,'$.old_fence')=o.fence
                    AND completed.environment_id=o.environment_id AND completed.instance_id=o.instance_id
                    AND completed.action='cleanup' AND completed.phase='settled' AND completed.receipt_digest IS NOT NULL
            )) FOR UPDATE)
        OR EXISTS (SELECT 1 FROM palimpsest_native_instances WHERE status NOT IN ('deleted','error') FOR UPDATE)
        OR EXISTS (SELECT 1 FROM palimpsest_native_effects WHERE state IN ('armed','uncertain') FOR UPDATE)
        OR EXISTS (SELECT 1 FROM palimpsest_native_resources WHERE run_id IS NOT NULL AND state <> 'absent' FOR UPDATE)
        OR EXISTS (SELECT 1 FROM palimpsest_native_resources WHERE state IN ('planned','retiring','uncertain') FOR UPDATE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal rotation requires drained runs and effects';
    END IF;
    SELECT key_id INTO v_previous FROM palimpsest_native_journal_keys WHERE epoch=v_epoch AND cutoff IS NULL FOR UPDATE;
    IF v_previous IS NULL THEN
        IF v_epoch <> 1 OR v_mode <> 'offline'
            OR EXISTS (SELECT 1 FROM palimpsest_native_journal_keys FOR UPDATE)
            OR EXISTS (SELECT 1 FROM palimpsest_native_instances
                       WHERE protected_command IS NOT NULL OR protected_nonce IS NOT NULL FOR UPDATE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal active key authority missing';
        END IF;
        SET v_next = v_epoch;
    ELSE
        IF EXISTS (SELECT 1 FROM palimpsest_native_journal_keys WHERE epoch>v_epoch
                   OR (epoch<>v_epoch AND cutoff IS NULL) FOR UPDATE) THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal key history is inconsistent';
        END IF;
        IF {_INVENTORY_CHECKS} THEN
            SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'native journal ciphertext inventory is inconsistent';
        END IF;
        {_RECORD_INVENTORY}
        SET v_next = v_epoch + 1;
    END IF;
    SET v_evidence = JSON_OBJECT('prior_epoch',CAST(v_epoch AS UNSIGNED),'retired_key',v_previous,
        'retired_field_cutoff',IF(v_previous IS NULL,NULL,{_FIELD_VERSION}),'retired_field_count',CAST(v_count AS UNSIGNED),
        'active_epoch',CAST(v_next AS UNSIGNED),'active_key',p_key);
    SET v_digest = CONCAT('sha256:',SHA2(CONCAT(p_installation,p_receipt,USER(),v_evidence),256));
    INSERT INTO palimpsest_native_admin_receipts
        (receipt_id, installation_id, actor, action, receipt_digest, evidence_json, created_us)
        VALUES (p_receipt,p_installation,v_actor,'journal-key-rotate',v_digest,v_evidence,
                CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED));
    IF v_previous IS NOT NULL THEN
        UPDATE palimpsest_native_journal_keys SET cutoff={_FIELD_VERSION}, retirement_receipt_id=p_receipt WHERE epoch=v_epoch;
    END IF;
    INSERT INTO palimpsest_native_journal_keys (epoch, key_id, activated_receipt_id) VALUES (v_next,p_key,p_receipt);
    UPDATE palimpsest_native_state_schema SET journal_epoch=v_next, revision=revision+1 WHERE singleton=1;
    SELECT v_digest;
END
"""


async def install_key_routine(ddl: AsyncConnection) -> None:
    await require_mariadb(ddl)
    if await ddl.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("journal key rotation requires the dedicated native database")
    inner = f"'{NATIVE_INNER_DEFINER}'@'%'"
    api = f"'{NATIVE_API}'@'%'"
    for suffix, privileges in {
        "state_schema": "SELECT (singleton, installation_id, schema_version, writer_protocol, journal_epoch, custody_mode, "
        "revision), UPDATE (journal_epoch, revision)",
        "environments": "SELECT (operation_id, state)",
        "operations": "SELECT (id, phase, action, environment_id, instance_id, fence, intent_digest, receipt_digest)",
        "instances": "SELECT (id, status, environment_id, project_id, run_id, sql_journal_json, historical, "
        "protected_command, protected_nonce)",
        "effects": "SELECT (state)",
        "resources": "SELECT (run_id, state)",
        "admin_receipts": "SELECT (receipt_id, receipt_digest, installation_id, environment_id, actor, action, evidence_json), INSERT",
        "journal_keys": "SELECT, INSERT, UPDATE (cutoff, retirement_receipt_id)",
        "retired_ciphertexts": "SELECT, INSERT",
    }.items():
        await ddl.execute(text(f"GRANT {privileges} ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {inner}"))
    for suffix in KEY_TABLES:
        await ddl.execute(text(f"GRANT SELECT ON {NATIVE_DATABASE}.palimpsest_native_{suffix} TO {api}"))
    await ddl.execute(text(_ROUTINE))
    await ddl.execute(text(f"CREATE ROLE IF NOT EXISTS {OPERATOR_ROLE}"))
    await ddl.execute(
        text(
            f"GRANT EXECUTE ON PROCEDURE {NATIVE_DATABASE}.palimpsest_native_rotate_journal_key "
            f"TO {inner}, {OPERATOR_ROLE}"
        )
    )


async def rotate_journal_key(
    engine: AsyncEngine,
    *,
    installation: str,
    expected_epoch: int,
    key_id: str,
    receipt_id: str,
    actor: str | None = None,
) -> str:
    """Record an operator's drained key transition without sending material to SQL."""
    try:
        if (
            str(UUID(installation)) != installation
            or str(UUID(receipt_id)) != receipt_id
            or type(expected_epoch) is not int
            or not 1 <= expected_epoch <= 2**63 - 2
            or not IDENTIFIER.fullmatch(key_id)
            or (actor is not None and not IDENTIFIER.fullmatch(actor))
        ):
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise NativeStateError("invalid native journal key command") from None
    args = dict(installation=installation, epoch=expected_epoch, key=key_id, receipt=receipt_id, actor=actor)

    async def execute(connection: AsyncConnection) -> str:
        result = await connection.scalar(
            text("CALL palimpsest_native_rotate_journal_key(:installation,:epoch,:key,:receipt,:actor)"), args
        )
        if not isinstance(result, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", result) is None:
            raise NativeStateError("native journal key rotation acknowledgement differs")
        return result

    return await acknowledged_transaction(engine, execute)


_ACTIVE = text("""
SELECT m.journal_epoch, k.key_id FROM palimpsest_native_state_schema m
JOIN palimpsest_native_journal_keys k ON k.epoch=m.journal_epoch AND k.cutoff IS NULL
WHERE m.singleton=1 AND m.installation_id=:installation
    AND m.schema_version=:protocol AND m.writer_protocol=:protocol
""")
_RETIRED = text("""
SELECT k.cutoff FROM palimpsest_native_retired_ciphertexts r
JOIN palimpsest_native_journal_keys k ON k.epoch=r.epoch AND k.key_id=:key
WHERE r.instance_id=:instance AND r.purpose=:purpose AND r.epoch=:epoch AND r.field_version=:version
    AND r.environment_id=:environment AND r.project_id=:project AND r.run_id=:run
    AND r.ciphertext_sha256=:sha AND r.field_version<=k.cutoff
""")


def _material(root: Path, key_id: str) -> bytes:
    try:
        if not IDENTIFIER.fullmatch(key_id):
            raise ValueError
        raw = private_bytes(root / "journal" / f"{key_id}.key", maximum=128).strip()
        if not re.fullmatch(rb"[0-9a-f]{64}", raw):
            raise ValueError
        return bytes.fromhex(raw.decode("ascii"))
    except (CloudEnvError, OSError, TypeError, ValueError):
        raise NativeEvidenceError("native journal key material unavailable or unsafe; HOLD") from None


class _BoundJournalCipher(JournalCipher):
    def __init__(self, active: str, keys: dict[str, JournalKey], retired: dict[JournalBinding, bytes]):
        super().__init__(active, keys)
        self._retired = retired

    def decrypt(self, binding: JournalBinding, envelope: dict) -> str | list[str]:
        if isinstance(envelope, dict) and envelope.get("key_id") != self.active:
            try:
                if canonical_json(envelope) != self._retired[binding]:
                    raise ValueError
            except (KeyError, ValueError, TypeError, RecursionError):
                raise NativeEvidenceError("retired native journal ciphertext is not eligible; HOLD") from None
        return super().decrypt(binding, envelope)


async def journal_cipher(
    connection: AsyncConnection,
    *,
    active_key_id: str,
    installation: str,
    epoch: int,
    instance_id: str | None = None,
    bindings: Iterable[tuple[JournalBinding, str]] = (),
    secrets_root: Path = NATIVE_SECRETS,
) -> JournalCipher:
    """Load only the active writer and retired keys for these exact SQL field bytes."""
    current = (
        await connection.execute(_ACTIVE, {"installation": installation, "protocol": NATIVE_SCHEMA_VERSION})
    ).one_or_none()
    if (
        current is None
        or current.key_id != active_key_id
        or type(epoch) is not int
        or not 1 <= epoch <= current.journal_epoch
        or (instance_id is None and epoch != current.journal_epoch)
    ):
        raise NativeEvidenceError("native journal key epoch differs; HOLD")
    keys = {active_key_id: JournalKey(_material(secrets_root, active_key_id), current.journal_epoch)}
    retired = {}
    for binding, encoded in bindings:
        try:
            if (
                instance_id is None
                or binding.installation != installation
                or binding.epoch != epoch
                or binding.field_version != _FIELD_VERSION
                or binding.purpose not in {"command", "correlation_nonce"}
                or not isinstance(encoded, str)
                or len(encoded) > 151000
            ):
                raise ValueError
            envelope = json.loads(encoded)
            key_id = envelope["key_id"]
            if (
                not IDENTIFIER.fullmatch(key_id)
                or set(envelope) != {"version", "key_id", "box"}
                or type(envelope["version"]) is not int
                or envelope["version"] != 1
                or not isinstance(envelope["box"], str)
                or not 40 <= len(envelope["box"]) <= 150000
            ):
                raise ValueError
            if epoch == current.journal_epoch:
                if key_id != active_key_id:
                    raise ValueError
                continue
            if key_id == active_key_id:
                raise ValueError
            cutoff = await connection.scalar(
                _RETIRED,
                dict(
                    key=key_id,
                    instance=instance_id,
                    purpose=binding.purpose,
                    epoch=epoch,
                    version=binding.field_version,
                    environment=binding.environment,
                    project=binding.project,
                    run=binding.run,
                    sha=hashlib.sha256(encoded.encode()).hexdigest(),
                ),
            )
            if cutoff is None:
                raise ValueError
            if key_id not in keys:
                keys[key_id] = JournalKey(_material(secrets_root, key_id), epoch, cutoff)
            retired[binding] = canonical_json(envelope)
        except (KeyError, ValueError, TypeError, AttributeError, RecursionError):
            raise NativeEvidenceError("retired native journal ciphertext is not eligible; HOLD") from None
    return _BoundJournalCipher(active_key_id, keys, retired)
