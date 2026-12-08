"""Offline-only MariaDB definitions for native authority. Never import into Hub Base."""

from __future__ import annotations

import re
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_DATABASE,
    NATIVE_INSPECTOR,
    NATIVE_PROBE,
    NATIVE_PROBE_PROTOCOL,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    require_mariadb,
)
from palimpsest_hub.services.native_state_keys import KEY_TABLES

_PREFIX = "palimpsest_native_"
_TABLES = {
    "state_schema": """
        singleton TINYINT PRIMARY KEY CHECK (singleton = 1), installation_id CHAR(36) NOT NULL UNIQUE,
        schema_version INT NOT NULL, writer_protocol INT NOT NULL,
        custody_mode ENUM('offline','importing','sql_active') NOT NULL,
        activation_receipt CHAR(71), journal_epoch BIGINT UNSIGNED NOT NULL DEFAULT 1,
        revision BIGINT UNSIGNED NOT NULL DEFAULT 0
    """,
    "admission_mutex": """
        name VARCHAR(64) PRIMARY KEY, revision BIGINT UNSIGNED NOT NULL DEFAULT 0
    """,
    "environments": """
        environment_id CHAR(36) PRIMARY KEY, marker CHAR(32) NOT NULL UNIQUE,
        deployment_id CHAR(36) NOT NULL, project_id CHAR(32) NOT NULL, user_id CHAR(32) NOT NULL,
        worker_id CHAR(36) NOT NULL, share_id CHAR(36) NOT NULL, export_path VARCHAR(1024) NOT NULL,
        legacy_path_digest CHAR(71), preparation_generation VARCHAR(64), grant_id VARCHAR(64),
        operation_id CHAR(36), fence BIGINT UNSIGNED NOT NULL DEFAULT 0,
        state ENUM('ready','owned','settling','held','disabled') NOT NULL DEFAULT 'disabled',
        revision BIGINT UNSIGNED NOT NULL DEFAULT 0,
        UNIQUE (deployment_id, worker_id), UNIQUE (deployment_id, share_id)
    """,
    "bindings": """
        environment_id CHAR(36) PRIMARY KEY, profile_alias VARCHAR(64) NOT NULL, profile_digest CHAR(71) NOT NULL,
        manifest_digest CHAR(71), image_id CHAR(36), receipt_digest CHAR(71) NOT NULL,
        revision BIGINT UNSIGNED NOT NULL DEFAULT 0,
        FOREIGN KEY (environment_id) REFERENCES palimpsest_native_environments (environment_id)
    """,
    "preparations": """
        environment_id CHAR(36) NOT NULL, generation VARCHAR(64) NOT NULL,
        credential_generation VARCHAR(64) NOT NULL, preparation_digest CHAR(71) NOT NULL,
        predecessor_digest CHAR(71), evidence_json JSON NOT NULL, created_us BIGINT UNSIGNED NOT NULL,
        PRIMARY KEY (environment_id, generation), FOREIGN KEY (environment_id) REFERENCES palimpsest_native_environments (environment_id)
    """,
    "grants": """
        environment_id CHAR(36) NOT NULL, grant_id VARCHAR(64) NOT NULL, digest CHAR(71) NOT NULL,
        approval_json JSON NOT NULL, expires_us BIGINT UNSIGNED NOT NULL, cleanup_expires_us BIGINT UNSIGNED NOT NULL,
        CHECK (cleanup_expires_us > expires_us),
        PRIMARY KEY (environment_id, grant_id), FOREIGN KEY (environment_id) REFERENCES palimpsest_native_environments (environment_id)
    """,
    "grant_usage": """
        environment_id CHAR(36) NOT NULL, grant_id VARCHAR(64) NOT NULL,
        state ENUM('eligible','suspended','revoked','historical') NOT NULL,
        revision BIGINT UNSIGNED NOT NULL DEFAULT 0, usage_json JSON NOT NULL,
        PRIMARY KEY (environment_id, grant_id), FOREIGN KEY (environment_id, grant_id) REFERENCES palimpsest_native_grants (environment_id, grant_id)
    """,
    "grant_events": """
        sequence BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY, environment_id CHAR(36) NOT NULL,
        grant_id VARCHAR(64) NOT NULL, action ENUM('registered','selected','suspended','revoked') NOT NULL,
        actor VARCHAR(128) NOT NULL, receipt_digest CHAR(71) NOT NULL UNIQUE, created_us BIGINT UNSIGNED NOT NULL,
        FOREIGN KEY (environment_id, grant_id) REFERENCES palimpsest_native_grants (environment_id, grant_id)
    """,
    "instances": """
        id CHAR(36) PRIMARY KEY, environment_id CHAR(36), preparation_generation VARCHAR(64),
        grant_id VARCHAR(64), run_id VARCHAR(71) NOT NULL UNIQUE,
        project_id CHAR(32) NOT NULL, created_by CHAR(32) NOT NULL, request_id CHAR(36) NOT NULL,
        request_digest CHAR(71) NOT NULL, profile VARCHAR(64) NOT NULL, profile_digest CHAR(71) NOT NULL,
        image_id CHAR(36) NOT NULL, manifest_digest CHAR(71) NOT NULL,
        display_name VARCHAR(64) NOT NULL, retain_requested BOOLEAN NOT NULL DEFAULT FALSE,
        status ENUM('creating','retained','resuming','deleting','deleted','held','error') NOT NULL,
        historical BOOLEAN NOT NULL DEFAULT FALSE,
        CHECK (historical OR (environment_id IS NOT NULL AND preparation_generation IS NOT NULL AND grant_id IS NOT NULL)),
        server_id CHAR(36), error_code VARCHAR(64), sql_journal_json JSON,
        protected_command JSON, protected_nonce JSON,
        created_at DATETIME(6) NOT NULL, updated_at DATETIME(6) NOT NULL,
        UNIQUE (project_id, request_id),
        FOREIGN KEY (environment_id, preparation_generation) REFERENCES palimpsest_native_preparations (environment_id, generation),
        FOREIGN KEY (environment_id, grant_id) REFERENCES palimpsest_native_grants (environment_id, grant_id)
    """,
    "grant_debits": """
        environment_id CHAR(36) NOT NULL, grant_id VARCHAR(64) NOT NULL, run_id VARCHAR(71) NOT NULL,
        charge_json JSON NOT NULL, debit_digest CHAR(71) NOT NULL UNIQUE, created_us BIGINT UNSIGNED NOT NULL,
        PRIMARY KEY (environment_id, grant_id, run_id),
        FOREIGN KEY (environment_id, grant_id) REFERENCES palimpsest_native_grants (environment_id, grant_id),
        FOREIGN KEY (run_id) REFERENCES palimpsest_native_instances (run_id)
    """,
    "resume_requests": """
        project_id CHAR(32) NOT NULL, request_id CHAR(36) NOT NULL, instance_id CHAR(36) NOT NULL,
        request_digest CHAR(71) NOT NULL, approval_digest CHAR(71) NOT NULL, created_at DATETIME(6) NOT NULL,
        terminal_status ENUM('retained','deleted','error'), terminal_receipt_digest CHAR(71),
        PRIMARY KEY (project_id, request_id), FOREIGN KEY (instance_id) REFERENCES palimpsest_native_instances (id)
    """,
    "resources": """
        environment_id CHAR(36) NOT NULL, kind VARCHAR(32) NOT NULL, role VARCHAR(71) NOT NULL,
        incarnation BIGINT UNSIGNED NOT NULL, run_id VARCHAR(71), provider_id VARCHAR(128),
        state ENUM('planned','confirmed','retiring','absent','uncertain') NOT NULL, binding_digest CHAR(71) NOT NULL,
        evidence_json JSON, PRIMARY KEY (environment_id, kind, role, incarnation),
        FOREIGN KEY (environment_id) REFERENCES palimpsest_native_environments (environment_id),
        FOREIGN KEY (run_id) REFERENCES palimpsest_native_instances (run_id)
    """,
    "operations": """
        id CHAR(36) PRIMARY KEY, environment_id CHAR(36) NOT NULL, fence BIGINT UNSIGNED NOT NULL,
        instance_id CHAR(36) NOT NULL, owner_nonce CHAR(36) NOT NULL, project_id CHAR(32) NOT NULL,
        user_id CHAR(32) NOT NULL, controller_id VARCHAR(64) NOT NULL, grant_id VARCHAR(64) NOT NULL,
        action ENUM('create','resume','delete','cleanup') NOT NULL, intent_digest CHAR(71) NOT NULL,
        phase ENUM('accepted','executing','settling','held','settled') NOT NULL, deadline_us BIGINT UNSIGNED NOT NULL,
        FOREIGN KEY (project_id, resume_request_id) REFERENCES palimpsest_native_resume_requests (project_id, request_id),
        settlement_digest CHAR(71), settlement_json JSON, receipt_digest CHAR(71), resume_request_id CHAR(36),
        UNIQUE (environment_id, fence),
        FOREIGN KEY (instance_id) REFERENCES palimpsest_native_instances (id),
        FOREIGN KEY (environment_id, grant_id) REFERENCES palimpsest_native_grants (environment_id, grant_id)
    """,
    "effects": """
        operation_id CHAR(36) NOT NULL, effect_seq INT UNSIGNED NOT NULL, one_shot_key CHAR(71) NOT NULL,
        binding_digest CHAR(71) NOT NULL, action VARCHAR(64) NOT NULL,
        state ENUM('armed','confirmed','no_call','uncertain','absent') NOT NULL, provider_id VARCHAR(128),
        receipt_digest CHAR(71), created_us BIGINT UNSIGNED NOT NULL,
        PRIMARY KEY (operation_id, effect_seq), UNIQUE (operation_id, one_shot_key), UNIQUE (operation_id, action),
        FOREIGN KEY (operation_id) REFERENCES palimpsest_native_operations (id)
    """,
    "admin_receipts": """
        receipt_id CHAR(36) PRIMARY KEY, installation_id CHAR(36) NOT NULL, environment_id CHAR(36),
        actor VARCHAR(128) NOT NULL, action VARCHAR(64) NOT NULL, receipt_digest CHAR(71) NOT NULL UNIQUE,
        evidence_json JSON NOT NULL, created_us BIGINT UNSIGNED NOT NULL,
        FOREIGN KEY (installation_id) REFERENCES palimpsest_native_state_schema (installation_id),
        FOREIGN KEY (environment_id) REFERENCES palimpsest_native_environments (environment_id)
    """,
    **KEY_TABLES,
}
_DB_NAME = re.compile(r"[A-Za-z0-9_]{1,64}", re.ASCII)
_PROBE_DEFINER = "palimpsest_native_probe_definer"
_PRESENCE_KEYS = {
    "environments": "environment_id",
    "preparations": "environment_id",
    "grants": "environment_id",
    "grant_usage": "environment_id",
    "grant_events": "sequence",
    "grant_debits": "environment_id",
    "instances": "id",
    "resume_requests": "project_id",
    "resources": "environment_id",
    "operations": "id",
    "effects": "operation_id",
    "admin_receipts": "receipt_id",
    "journal_keys": "epoch",
    "retired_ciphertexts": "instance_id",
}


async def install_copy_probe(
    connection: AsyncConnection,
    general_database: str,
    *,
    destination_only: bool = False,
    reviewed_writer: tuple[str, int, str] | None = None,
) -> None:
    """Install a presence-only probe without creating native state or legacy tables."""
    await require_mariadb(connection)
    if not _DB_NAME.fullmatch(general_database) or general_database == NATIVE_DATABASE:
        raise NativeStateError("native copy probe needs the exact ordinary Hub database")
    if destination_only and reviewed_writer is None:
        raise NativeStateError("destination-only copy probe requires a reviewed SQL writer endpoint")
    general = f"`{general_database}`"
    native = f"`{NATIVE_DATABASE}`"
    probe_user = f"'{_PROBE_DEFINER}'@'%'"
    inspector_user = f"'{NATIVE_INSPECTOR}'@'%'"
    qualify = f"{general}.{NATIVE_PROBE}"
    legacy_keys = {_PREFIX + "instances": "id", _PREFIX + "resume_requests": "project_id"}
    native_keys = {_PREFIX + name: column for name, column in _PRESENCE_KEYS.items()}
    marker = _PREFIX + "state_schema"
    native_tables = {_PREFIX + name for name in _TABLES}
    # The locked definer can discover every object in these two schemas, even
    # when neither native state nor legacy tables have ever been installed.
    for schema in (general, native):
        await connection.execute(text(f"GRANT SHOW VIEW ON {schema}.* TO {probe_user}"))
    metadata = text(
        "SELECT TABLE_NAME, TABLE_TYPE, ENGINE FROM information_schema.TABLES WHERE BINARY TABLE_SCHEMA=:schema"
    )
    conditions = [
        "(SELECT COUNT(*) FROM information_schema.SCHEMA_PRIVILEGES "
        f"WHERE GRANTEE=CONCAT(QUOTE('{_PROBE_DEFINER}'),'@',QUOTE('%')) AND PRIVILEGE_TYPE='SHOW VIEW' "
        f"AND BINARY TABLE_SCHEMA IN ('{general_database}','{NATIVE_DATABASE}'))<>2"
    ]
    for name, schema, expected, catalog_filter in (
        (general_database, general, set(legacy_keys), f"AND LEFT(TABLE_NAME,{len(_PREFIX)})='{_PREFIX}'"),
        (NATIVE_DATABASE, native, native_tables, ""),
    ):
        observed = {
            row.TABLE_NAME: (row.TABLE_TYPE, row.ENGINE)
            for row in await connection.execute(metadata, {"schema": name})
            if schema == native or row.TABLE_NAME.startswith(_PREFIX)
        }
        catalog = f"FROM information_schema.TABLES WHERE BINARY TABLE_SCHEMA='{name}' {catalog_filter}"
        exists = await connection.scalar(
            text("SELECT EXISTS(SELECT 1 FROM information_schema.SCHEMATA WHERE BINARY SCHEMA_NAME=:schema)"),
            {"schema": name},
        )
        if not observed and (schema == general or not exists):
            conditions.append(f"EXISTS (SELECT 1 {catalog})")
            if schema == native:
                # An explicitly created but uninitialized native schema is not
                # evidence that an offline bootstrap or restore finished.
                conditions.append(
                    f"EXISTS (SELECT 1 FROM information_schema.SCHEMATA WHERE BINARY SCHEMA_NAME='{name}')"
                )
            continue
        if observed.keys() != expected or any(
            kind != "BASE TABLE" or engine != "InnoDB" for kind, engine in observed.values()
        ):
            conditions.append("TRUE")
            continue
        names = ", ".join(f"'{table}'" for table in sorted(expected))
        conditions.extend(
            (
                f"(SELECT COUNT(*) {catalog})<>{len(expected)}",
                f"EXISTS (SELECT 1 {catalog} AND (BINARY TABLE_NAME NOT IN ({names}) "
                "OR TABLE_TYPE<>'BASE TABLE' OR NOT (ENGINE <=> 'InnoDB')))",
            )
        )
        for table, column in (legacy_keys if schema == general else native_keys).items():
            await connection.execute(text(f"GRANT SELECT (`{column}`) ON {schema}.{table} TO {probe_user}"))
            conditions.append(f"EXISTS (SELECT `{column}` FROM {schema}.{table} LIMIT 1)")
        if schema == native:
            marker_columns = "singleton, schema_version, writer_protocol, custody_mode, activation_receipt"
            await connection.execute(text(f"GRANT SELECT ({marker_columns}) ON {schema}.{marker} TO {probe_user}"))
            conditions.extend(
                (
                    f"(SELECT COUNT(singleton) FROM {schema}.{marker})<>1",
                    f"NOT EXISTS (SELECT singleton FROM {schema}.{marker} WHERE singleton=1 "
                    f"AND schema_version={NATIVE_SCHEMA_VERSION} AND writer_protocol={NATIVE_SCHEMA_VERSION} "
                    "AND custody_mode='offline' AND activation_receipt IS NULL)",
                )
            )
    scope = "destination-only" if destination_only else "source-and-destination"
    binding = "NULL, NULL, NULL"
    if reviewed_writer is not None:
        host, port, login = reviewed_writer
        # Hex literals embed reviewed text without relying on server SQL escaping modes.
        binding = f"CONVERT(0x{host.encode().hex()} USING utf8mb4), {int(port)}, CONVERT(0x{login.encode().hex()} USING utf8mb4)"
    await connection.execute(
        text(
            f"CREATE OR REPLACE DEFINER={probe_user} PROCEDURE {qualify}() SQL SECURITY DEFINER READS SQL DATA "
            f"SELECT '{NATIVE_PROBE_PROTOCOL}', '{general_database}', IF({' OR '.join(conditions)}, 'blocked', 'empty'), "
            f"'{scope}', {binding}"
        )
    )
    await connection.execute(text(f"GRANT EXECUTE ON PROCEDURE {qualify} TO {inspector_user}"))
    await connection.execute(text(f"GRANT EXECUTE ON PROCEDURE {qualify} TO {probe_user}"))


async def grant_schema_projection(connection: AsyncConnection) -> None:
    fields = (
        "singleton, installation_id, schema_version, writer_protocol, custody_mode, activation_receipt, journal_epoch"
    )
    await connection.execute(
        text(f"GRANT SELECT ({fields}) ON {NATIVE_DATABASE}.{_PREFIX}state_schema TO '{NATIVE_API}'@'%'")
    )
    receipt_fields = "receipt_digest, installation_id, action"
    await connection.execute(
        text(f"GRANT SELECT ({receipt_fields}) ON {NATIVE_DATABASE}.{_PREFIX}admin_receipts TO '{NATIVE_API}'@'%'")
    )
    instance_fields = (
        "id, project_id, created_by, request_id, request_digest, display_name, retain_requested, image_id, manifest_digest, profile, "
        "status, server_id, run_id, error_code, created_at, updated_at, historical, sql_journal_json, "
        "environment_id, preparation_generation, grant_id, profile_digest, protected_command, protected_nonce"
    )
    await connection.execute(
        text(f"GRANT SELECT ({instance_fields}) ON {NATIVE_DATABASE}.{_PREFIX}instances TO '{NATIVE_API}'@'%'")
    )
    await connection.execute(
        text(
            "GRANT SELECT (project_id, request_id, instance_id, request_digest) "
            f"ON {NATIVE_DATABASE}.{_PREFIX}resume_requests TO '{NATIVE_API}'@'%'"
        )
    )
    for suffix, columns in {
        "environments": "environment_id, marker, deployment_id, project_id, user_id, worker_id, share_id, export_path, "
        "preparation_generation, grant_id, operation_id, state, fence",
        "bindings": "environment_id, profile_alias, profile_digest, manifest_digest",
        "preparations": "environment_id, generation, credential_generation, preparation_digest, evidence_json",
        "grants": "environment_id, grant_id, digest, approval_json, expires_us, cleanup_expires_us",
        "grant_usage": "environment_id, grant_id, state, usage_json",
        "resources": "environment_id, kind, role, incarnation, run_id, provider_id, state, binding_digest, evidence_json",
    }.items():
        await connection.execute(
            text(f"GRANT SELECT ({columns}) ON {NATIVE_DATABASE}.{_PREFIX}{suffix} TO '{NATIVE_API}'@'%'")
        )


def _ddl(name: str, definition: str) -> str:
    return f"CREATE TABLE {_PREFIX}{name} ({definition}) ENGINE=InnoDB DEFAULT CHARSET=ascii COLLATE=ascii_bin"


def _definition_signature(ddl: str) -> str:
    # Exclude only the free-running AUTO_INCREMENT option from inventory output.
    return re.sub(r" AUTO_INCREMENT=[0-9]+(?= )", "", ddl)


async def inspect_schema(connection: AsyncConnection) -> dict[str, str]:
    if await connection.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("native bootstrap must target the dedicated native database")
    tables = (await connection.execute(text("SHOW FULL TABLES"))).all()
    known = {_PREFIX + name for name in _TABLES}
    if any(row[0] not in known or row[1] != "BASE TABLE" for row in tables):
        raise NativeStateError("native schema contains unknown tables or views; offline reconciliation required")
    return {
        name: _definition_signature((await connection.execute(text(f"SHOW CREATE TABLE {name}"))).one()[1])
        for name, _ in tables
    }


async def _publication_reference(connection: AsyncConnection, general_database: str) -> tuple[str, str, str]:
    if not _DB_NAME.fullmatch(general_database) or general_database == NATIVE_DATABASE:
        raise NativeStateError("native schema requires the exact distinct ordinary Hub database")
    target = f"`{general_database}`.palimpsest_hub_published_images"
    column = (
        await connection.execute(
            text(
                "SELECT COLUMN_TYPE, CHARACTER_SET_NAME, COLLATION_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA=:schema AND TABLE_NAME='palimpsest_hub_published_images' AND COLUMN_NAME='id'"
            ),
            {"schema": general_database},
        )
    ).one_or_none()
    primary = (await connection.execute(text(f"SHOW INDEX FROM {target} WHERE Key_name='PRIMARY'"))).mappings().all()
    if (
        column is None
        or column[0] != "char(36)"
        or any(not _DB_NAME.fullmatch(value or "") for value in column[1:])
        or [part["Column_name"] for part in primary] != ["id"]
    ):
        raise NativeStateError("ordinary Hub publication key is incompatible with the native schema")
    return target, column[1], column[2]


async def bootstrap_schema(
    connection: AsyncConnection, *, general_database: str, installation_id: str | None = None
) -> str:
    """Install the empty ledger on a drained cluster. Never re-seed an existing ledger."""
    await require_mariadb(connection)
    expected = {_PREFIX + name for name in _TABLES}
    present = await inspect_schema(connection)
    if present:
        # An interrupted MariaDB DDL sequence is durable. Do not repair guessed
        # schemas or replace an existing marker with another installation.
        raise NativeStateError("native schema already exists; inspect and reconcile it offline before retrying")
    identity = installation_id or str(uuid4())
    if str(UUID(identity)) != identity:
        raise NativeStateError("native installation ID must be a canonical UUID")
    target, charset, collation = await _publication_reference(connection, general_database)
    for name, definition in _TABLES.items():
        if name == "instances":
            definition = definition.replace(
                "image_id CHAR(36) NOT NULL", f"image_id CHAR(36) CHARACTER SET {charset} COLLATE {collation} NOT NULL"
            )
            definition += (
                f", CONSTRAINT fk_native_publication FOREIGN KEY (image_id) REFERENCES {target} (id) "
                "ON DELETE RESTRICT ON UPDATE RESTRICT"
            )
        await connection.execute(text(_ddl(name, definition)))
    if set(await inspect_schema(connection)) != expected:
        raise NativeStateError("native schema bootstrap is incomplete; offline reconciliation required")
    await connection.execute(
        text(
            "INSERT INTO palimpsest_native_state_schema "
            "(singleton, installation_id, schema_version, writer_protocol, custody_mode) "
            "VALUES (1, :identity, :version, :version, 'offline')"
        ),
        {"identity": identity, "version": NATIVE_SCHEMA_VERSION},
    )
    await connection.execute(
        text("INSERT INTO palimpsest_native_admission_mutex (name) VALUES ('build-api:native-admission')")
    )
    await connection.commit()
    return identity
