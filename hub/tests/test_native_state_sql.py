from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from palimpsest_local.cloud_env import SCHEMA, CloudEnv, CloudEnvError
from palimpsest_local.native_material import add_parser
from palimpsest_local.nova_native_cloud import _digest as legacy_digest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from palimpsest_hub import native_state_admin, ordinary_copy_drain
from palimpsest_hub.api import native_instances as routes
from palimpsest_hub.migrate import MigrationError, _require_no_native_state
from palimpsest_hub.native_state_schema import bootstrap_schema, grant_schema_projection, install_copy_probe
from palimpsest_hub.services import (
    native_state_connection,
    native_state_effects,
    native_state_reads,
    native_state_runtime,
)
from palimpsest_hub.services.native_state_connection import (
    NativeStateError,
    UnknownNativeCommit,
    acknowledged_transaction,
    active_installation,
)
from palimpsest_hub.services.native_state_effects import (
    ExecutorFence,
    TerminalOutcome,
    dispatch_effect,
    install_transition_routine,
    settle_operation,
    transition,
)
from palimpsest_hub.services.native_state_evidence import (
    EffectReceipt,
    JournalBinding,
    JournalCipher,
    JournalKey,
    MountBinding,
    NativeEvidenceError,
    ReceiptSpool,
    digest,
)
from palimpsest_hub.services.native_state_grants import SQL_GRANT_SCHEMA, grant_command, install_grant_routine
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE, install_hold_release, release_no_call_hold
from palimpsest_hub.services.native_state_import import import_sql_history, locked_legacy, sql_history_inventory
from palimpsest_hub.services.native_state_keys import install_key_routine


def test_journal_envelope_binds_epoch_identity_and_typed_field():
    old_key = JournalKey(b"a" * 32, 1)
    binding = JournalBinding(str(uuid4()), str(uuid4()), "a" * 32, "native-test", "command", 5, 1)
    original = JournalCipher("old", {"old": old_key})
    encrypted = original.encrypt(binding, ["printf", "private"])
    assert encrypted != original.encrypt(binding, ["printf", "private"])
    assert "private" not in str(encrypted)
    rotated = JournalCipher("new", {"new": JournalKey(b"b" * 32, 2), "old": replace(old_key, cutoff=5)})
    assert rotated.decrypt(binding, encrypted) == ["printf", "private"]
    for wrong in (
        replace(binding, project="b" * 32),
        replace(binding, environment=str(uuid4())),
        replace(binding, field_version=6),
        replace(binding, purpose="correlation_nonce"),
        replace(binding, epoch=2),
    ):
        with pytest.raises(NativeEvidenceError, match="authenticated"):
            rotated.decrypt(wrong, encrypted)
    with pytest.raises(NativeEvidenceError, match="authenticated"):
        rotated.decrypt(binding, encrypted | {"key_id": "new"})
    with pytest.raises(NativeEvidenceError, match="epoch"):
        rotated.encrypt(binding, ["printf", "private"])


def test_mount_binding_rejects_replaced_read_only_and_nested_bind():
    path = Path("/var/lib/palimpsest/native-evidence")
    mount = MountBinding("8:1", "ext4", "/dev/rbd0", "/evidence-a")
    device = os.makedev(8, 1)
    row = f"42 13 8:1 /evidence-a {path} rw,relatime - ext4 /dev/rbd0 rw\n"
    mount._verify_table(path, device, [row])
    for rows in (
        [row.replace("/dev/rbd0", "/dev/rbd1")],
        [row.replace("rw,relatime", "ro,relatime")],
        [row, row.replace(str(path), str(path / "child"))],
    ):
        with pytest.raises(NativeEvidenceError, match="HOLD"):
            mount._verify_table(path, device, rows)
    with pytest.raises(NativeEvidenceError, match="verified mount"):
        mount._verify_table(path, os.makedev(8, 2), [row])


def test_receipt_spool_is_immutable_and_secret_free(native_private_tmp_path, monkeypatch):
    path = native_private_tmp_path / "evidence"
    path.mkdir(mode=0o700)
    mount = MountBinding("8:1", "ext4", "/dev/rbd0", "/evidence-a")
    verified = []
    monkeypatch.setattr(MountBinding, "verify", lambda self, directory, fd: verified.append((self, directory)))
    spool = ReceiptSpool(path, mount, limit=2)
    receipt = EffectReceipt(
        str(uuid4()),
        str(uuid4()),
        str(uuid4()),
        1,
        1,
        "controller-a",
        digest({"bound": 1}),
        None,
        str(uuid4()),
        "assigned",
    )
    spool.preflight()
    spool.record(receipt)
    (saved,) = path.iterdir()
    before = saved.read_bytes()
    assert json.loads(before)["resource_id"] == receipt.resource_id
    assert saved.stat().st_mode & 0o777 == 0o600
    assert verified == [(mount, path), (mount, path)]
    with pytest.raises(NativeEvidenceError, match="could not be published"):
        spool.record(receipt)
    assert saved.read_bytes() == before
    with pytest.raises(NativeEvidenceError, match="allowlist"):
        spool.record(replace(receipt, resource_id="provider-secret"))


def test_legacy_inventory_digest_and_locked_handoff(native_private_tmp_path):
    env = native_private_tmp_path / "native"
    env.mkdir(mode=0o700)
    lock, file = env / "operation.lock", env / "state.json"
    lock.touch(mode=0o600)
    file.touch(mode=0o600)
    prep = {"status": "prepared", "path": "historical-private-path"}
    failed = {"status": "cleaned", "outcome": "failure"}
    history = [{"role": "native-succeeded"}, {"role": "native-failed", "kind": "native_ports"}]
    legacy = {
        "schema": SCHEMA,
        "name": env.name,
        "history": history,
        "native": {"preparation": prep, "runs": {"native-failed": failed, "native-succeeded": {"outcome": "success"}}},
    }
    file.write_text(json.dumps(legacy))
    with lock.open("r+") as writer:
        fcntl.flock(writer, fcntl.LOCK_EX)
        with pytest.raises(NativeStateError, match="not drained"), locked_legacy(env):
            pytest.fail("inventory entered a live writer's lock")
    environment_id, import_id = str(uuid4()), str(uuid4())
    with locked_legacy(env) as snapshot:
        inventory = snapshot.inventory()
        assert inventory["preparation_sha256"] == legacy_digest(prep)
        assert inventory["history_sha256"] == legacy_digest({"history": history[1:]})
        assert inventory["runs"] == {"native-failed": legacy_digest(failed)}
        (env / "hub-sql-hold.json").symlink_to("missing")
        with pytest.raises(NativeStateError, match="held"):
            snapshot._publish_handoff(
                environment_id=environment_id, import_id=import_id, reserved_snapshot_digest=snapshot.snapshot_digest
            )
        (env / "hub-sql-hold.json").unlink()
        with pytest.raises(NativeStateError, match="changed"):
            snapshot._publish_handoff(
                environment_id=environment_id, import_id=import_id, reserved_snapshot_digest=digest({"wrong": True})
            )
        snapshot._publish_handoff(
            environment_id=environment_id, import_id=import_id, reserved_snapshot_digest=snapshot.snapshot_digest
        )
    with locked_legacy(env) as snapshot:
        before = file.read_bytes()
        snapshot._publish_handoff(
            environment_id=environment_id, import_id=import_id, reserved_snapshot_digest=inventory["snapshot_digest"]
        )
        assert file.read_bytes() == before
    with pytest.raises(CloudEnvError, match="handed off"):
        CloudEnv(env.name, root=env.parent)


@pytest.mark.asyncio
async def test_sqlite_native_schema_is_refused_before_any_ddl():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.connect() as conn:
            with pytest.raises(NativeStateError, match="MariaDB"):
                await bootstrap_schema(conn, general_database="ordinary")
            assert await conn.scalar(text("SELECT COUNT(*) FROM sqlite_master")) == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("configured", [False, True])
async def test_native_routes_cannot_fall_back_to_legacy_without_active_sql(tmp_path, monkeypatch, configured):
    settings = SimpleNamespace(palimpsest_hub_native_sql_enabled=configured)
    monkeypatch.setattr(routes, "get_settings", lambda: settings)
    monkeypatch.setattr(native_state_reads, "NATIVE_SECRETS", tmp_path.resolve())
    app = FastAPI()
    app.include_router(routes.router)
    for dependency in (routes._native_controller, routes._native_inventory, routes._native_writer):
        app.dependency_overrides[dependency] = lambda: {"project_id": "a" * 32, "user_id": "b" * 32}

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        identity = str(uuid4())
        payload = {
            "request_id": str(uuid4()),
            "name": "native-test",
            "image_id": str(uuid4()),
            "profile": "native",
            "timeout": 1,
            "command": ["true"],
        }
        for method, url, kwargs in (
            ("GET", "/native-instances", {}),
            ("GET", f"/native-instances/{identity}", {}),
            ("POST", "/native-instances", {"json": payload}),
            ("POST", f"/native-instances/{identity}/resume", {"json": {"request_id": str(uuid4())}}),
            ("DELETE", f"/native-instances/{identity}", {}),
        ):
            response = await client.request(method, url, **kwargs)
            assert response.status_code == 503
            assert response.json() == {"detail": "Native SQL authority unavailable"}


async def _denied(conn, statement, *params, codes=(1142, 1143, 1370)):
    with pytest.raises(DBAPIError) as error:
        await conn.execute(text(statement), *params)
    assert error.value.orig.args[0] in codes


async def _assert_effective_privileges(db, ddl_engine, api, inspector, ordinary):
    general, native = db.general, db.native
    image = f"{general}.palimpsest_hub_published_images"
    instance = f"{native}.palimpsest_native_instances"
    marker = f"{native}.palimpsest_native_state_schema"
    probe = f"{general}.palimpsest_native_migration_preflight"
    admin = db.engine(native, "palimpsest_native_admin")
    worker = db.engine(general, "build_worker")
    async with api.connect() as conn:
        assert await conn.scalar(text(f"SELECT singleton FROM {marker}")) == 1
        await _denied(conn, f"UPDATE {marker} SET custody_mode='sql_active'")
        await _denied(conn, f"DELETE FROM {instance} WHERE id IS NULL")
        await _denied(conn, f"SELECT evidence_json FROM {native}.palimpsest_native_admin_receipts")
        await _denied(conn, f"SELECT journal_json FROM {general}.palimpsest_native_instances")
        await _denied(conn, f"INSERT INTO {image} VALUES (:id)", {"id": str(uuid4())})
        await _denied(conn, f"CALL {probe}()")

    async with inspector.connect() as conn:
        assert (await conn.execute(text(f"CALL {probe}()"))).one()[2] == "empty"
        await _denied(conn, f"SELECT journal_json FROM {general}.palimpsest_native_instances")
        await _denied(conn, f"SELECT id FROM {instance}")
        await _denied(conn, f"INSERT INTO {image} VALUES (:id)", {"id": str(uuid4())})
    async with admin.connect() as conn:
        await _denied(conn, f"DELETE FROM {native}.palimpsest_native_grants WHERE grant_id IS NULL")
        await _denied(conn, f"UPDATE {native}.palimpsest_native_grant_usage SET state='eligible'")
        await _denied(conn, f"INSERT INTO {image} VALUES (:id)", {"id": str(uuid4())})

    for definer in ("palimpsest_native_definer", "palimpsest_native_inner_definer", "palimpsest_native_probe_definer"):
        with pytest.raises(DBAPIError) as error:
            async with db.engine(None, definer).connect():
                pytest.fail("A native definer must not be able to log in")
        assert error.value.orig.args[0] == 4151

    async with ddl_engine.connect() as ddl:
        await ddl.execute(text(f"CREATE SQL SECURITY INVOKER VIEW {general}.fixture_view AS SELECT 1 AS marker"))
        await ddl.execute(text(f"CREATE PROCEDURE {general}.fixture_routine() SQL SECURITY INVOKER SELECT 1"))
        for index, (definer, statement, allowed) in enumerate(
            (
                ("palimpsest_native_inner_definer", f"SELECT singleton FROM {marker}", True),
                ("palimpsest_native_inner_definer", f"SELECT id FROM {image}", False),
                ("palimpsest_native_inner_definer", f"INSERT INTO {image} SELECT id FROM {image} WHERE 1=0", False),
                ("palimpsest_native_probe_definer", f"SELECT singleton FROM {marker}", True),
                (
                    "palimpsest_native_probe_definer",
                    f"SELECT journal_json FROM {general}.palimpsest_native_instances",
                    False,
                ),
                ("palimpsest_native_probe_definer", f"UPDATE {marker} SET revision=0", False),
                ("palimpsest_native_inner_definer", f"DELETE FROM {instance} WHERE id IS NULL", False),
            )
        ):
            # Run inert statements under the real locked identity, without granting a login.
            routine = f"{general}.fixture_definer_{index}"
            await ddl.execute(
                text(f"CREATE DEFINER=`{definer}`@`%` PROCEDURE {routine}() SQL SECURITY DEFINER {statement}")
            )
            await ddl.execute(text(f"GRANT EXECUTE ON PROCEDURE {routine} TO `{definer}`@`%`"))
            if allowed:
                assert await ddl.scalar(text(f"CALL {routine}()")) == 1
            else:
                await _denied(ddl, f"CALL {routine}()")

    for engine in (ordinary, worker):
        async with engine.connect() as conn:
            assert await conn.scalar(text(f"SELECT COUNT(id) FROM {image}")) == 0
            await _denied(conn, f"SELECT singleton FROM {marker}")
            await _denied(conn, f"UPDATE {marker} SET custody_mode='sql_active'")
            await _denied(
                conn, f"CALL {native}.palimpsest_native_manage_grant(NULL, NULL, NULL, NULL, NULL, NULL)", codes=(1370,)
            )
            await _denied(conn, f"CALL {probe}()", codes=(1370,))
            await _denied(conn, f"CREATE VIEW {general}.fixture_new_view AS SELECT 1")
            await _denied(conn, f"DROP VIEW {general}.fixture_view")
            await _denied(conn, f"CREATE PROCEDURE {general}.fixture_new_routine() SELECT 1", codes=(1044, 1142))
            await _denied(conn, f"ALTER PROCEDURE {general}.fixture_routine COMMENT 'fixture'")
            await _denied(
                conn,
                f"CREATE TRIGGER {general}.fixture_trigger BEFORE INSERT ON {image} FOR EACH ROW SET NEW.id = NEW.id",
            )


@pytest.mark.asyncio
async def test_ordinary_copy_cli_accepts_only_exact_complete_stopped_writer_proof(
    native_mariadb,
    native_private_tmp_path,
    monkeypatch,
):
    db = native_mariadb
    private = native_private_tmp_path
    parser = argparse.ArgumentParser()
    add_parser(parser.add_subparsers(required=True))
    now = int(time.time())

    def write(name, contents):
        path = private / name
        path.touch(mode=0o600, exist_ok=True)
        path.write_text(json.dumps(contents))
        return str(path), hashlib.sha256(path.read_bytes()).hexdigest()

    inventory, inventory_hash = write(
        "inventory.json",
        {
            "schema": "palimpsest.ordinary-copy-inventory.v1",
            "ordinary_database": db.general,
            "ordinary_user": "ordinary_hub",
            "sql_endpoint": {"host": db.root.url.host, "port": db.root.url.port},
            "controllers": {"hub-one": {"docker": ["palimpsest-api"], "systemd": ["palimpsest-worker.service"]}},
        },
    )
    barrier, barrier_hash = write(
        "barrier.json",
        {
            "controllers": ["hub-one"],
            "inventory_sha256": inventory_hash,
            "maintenance_barrier": True,
            "legacy_writers_excluded": True,
            "native_disabled": True,
            "expires_at": now + 300,
        },
    )
    reviewed = [
        "--ordinary-database",
        db.general,
        "--ordinary-user",
        "ordinary_hub",
        "--inventory-file",
        inventory,
        "--inventory-sha256",
        inventory_hash,
        "--barrier-file",
        barrier,
        "--barrier-sha256",
        barrier_hash,
    ]
    calls = []

    def observe(*command):
        calls.append(command)
        if command[0] == "docker":
            return objects["docker"]
        return objects["systemd"]

    opens = []

    ddl_url = db.engine(db.general).url
    selected_url = ddl_url

    def choose_engine(path, *, account):
        opens.append((path, account))
        return create_async_engine(selected_url)

    monkeypatch.setattr(native_state_connection, "native_engine", choose_engine)
    monkeypatch.setattr(ordinary_copy_drain.socket, "gethostname", lambda: "hub-one")
    monkeypatch.setattr(ordinary_copy_drain, "_command", observe)
    monkeypatch.setattr(ordinary_copy_drain.time, "time", lambda: now)
    observe_args = parser.parse_args(["native", "schema", "observe-copy-drain", *reviewed])
    objects = {
        "docker": '"/palimpsest-api" "running"',
        "systemd": "\n".join(
            (
                "Id=palimpsest-worker.service",
                "LoadState=loaded",
                "ActiveState=inactive",
                "SubState=dead",
                "MainPID=0",
                "ControlPID=0",
                "Job=0",
            )
        ),
    }
    with pytest.raises(CloudEnvError):
        await native_state_admin.run(observe_args)
    objects["docker"] = '"/palimpsest-api" "exited"'
    stopped_worker = objects["systemd"]
    objects["systemd"] += "\nActiveState=active"
    with pytest.raises(CloudEnvError):
        await native_state_admin.run(observe_args)
    objects["systemd"] = stopped_worker
    observation = await native_state_admin.run(observe_args)
    assert observation["controller"] == "hub-one" and observation["writers_stopped"] is True
    assert {item[0] for item in calls} == {"docker", "systemctl"} and not opens

    probe, _ = write("probe.json", [observation])
    arguments = [
        "native",
        "schema",
        "install-copy-probe",
        *reviewed,
        "--connection-file",
        str(private / "ddl.conf"),
        "--probe-file",
        probe,
    ]
    install_args = parser.parse_args(arguments)
    for bad in (
        [],
        [observation | {"controller": "unreviewed"}],
        [observation | {"inventory_sha256": "a" * 64}],
        [observation | {"barrier_sha256": "a" * 64}],
        [observation | {"observed_unix": now - 301}],
        [observation | {"writers_stopped": False}],
    ):
        write("probe.json", bad)
        with pytest.raises(CloudEnvError):
            await native_state_admin.run(install_args)
        assert not opens

    write("probe.json", [observation])
    bad_args = parser.parse_args([*arguments, "--inventory-sha256", "a" * 64])
    with pytest.raises(CloudEnvError):
        await native_state_admin.run(bad_args)
    assert not opens
    _, mismatch_hash = write(
        "barrier.json",
        {
            "controllers": ["hub-one", "hub-two"],
            "inventory_sha256": inventory_hash,
            "maintenance_barrier": True,
            "legacy_writers_excluded": True,
            "native_disabled": True,
            "expires_at": now + 300,
        },
    )
    with pytest.raises(CloudEnvError):
        await native_state_admin.run(parser.parse_args([*arguments, "--barrier-sha256", mismatch_hash]))
    assert not opens

    write(
        "barrier.json",
        {
            "controllers": ["hub-one"],
            "inventory_sha256": inventory_hash,
            "maintenance_barrier": True,
            "legacy_writers_excluded": True,
            "native_disabled": True,
            "expires_at": now + 300,
        },
    )
    # Same database and login: neither a host alias nor a different port is authorized.
    for wrong in (ddl_url.set(host="localhost"), ddl_url.set(port=1 if ddl_url.port != 1 else 2)):
        selected_url = wrong
        with pytest.raises(CloudEnvError):
            await native_state_admin.run(install_args)
    assert len(opens) == 2
    selected_url = ddl_url
    check_writers = native_state_admin._check_connected_writers

    with monkeypatch.context() as scoped:

        async def expire(connection, username):
            await check_writers(connection, username)
            scoped.setattr(ordinary_copy_drain.time, "time", lambda: now + 300)

        scoped.setattr(native_state_admin, "_check_connected_writers", expire)
        with pytest.raises(CloudEnvError):
            await native_state_admin.run(install_args)
    async with db.root.connect() as ddl:
        assert (
            await ddl.scalar(
                text(
                    "SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=:database "
                    "AND ROUTINE_NAME='palimpsest_native_migration_preflight'"
                ),
                {"database": db.general},
            )
            == 0
        )
    writer = db.engine(db.general, "ordinary_hub")
    async with writer.connect():
        with pytest.raises(CloudEnvError):
            await native_state_admin.run(install_args)
    await writer.dispose()
    assert len(opens) == 4
    async with db.root.connect() as ddl:
        await ddl.execute(text(f"DROP DATABASE `{db.native}`"))
        try:
            assert await native_state_admin.run(install_args) == {
                "database": db.general,
                "probe": "native-copy-preflight-v3",
                "scope": "source-and-destination",
            }
        finally:
            await ddl.execute(text(f"CREATE DATABASE IF NOT EXISTS `{db.native}`"))

    native_probe, _ = write(
        "native-probe.json",
        {
            "schema": "palimpsest.native-drain-probe.v1",
            "controllers": ["hub-one"],
            "barrier_sha256": barrier_hash,
            "observed_unix": now,
            "api_stopped": True,
            "native_disabled": True,
        },
    )
    bootstrap = parser.parse_args(
        [
            "native",
            "schema",
            "bootstrap",
            "--ordinary-database",
            db.general,
            "--ordinary-user",
            "ordinary_hub",
            "--barrier-file",
            barrier,
            "--barrier-sha256",
            barrier_hash,
            "--probe-file",
            native_probe,
            "--connection-file",
            str(private / "ddl.conf"),
        ]
    )
    with pytest.raises(CloudEnvError):
        await native_state_admin.run(bootstrap)
    assert len(opens) == 5


@pytest.mark.asyncio
async def test_copy_inspector_independent_of_native_bootstrap(native_mariadb):
    db = native_mariadb
    runtime = db.engine(db.general, "ordinary_hub")
    inspector = db.engine(db.general, "palimpsest_native_inspector")
    url = inspector.url.render_as_string(hide_password=False)

    async def require_empty():
        async with runtime.connect() as connection:
            await _require_no_native_state(connection, url)

    async with db.root.connect() as ddl:
        await ddl.execute(text(f"DROP DATABASE `{db.native}`"))
        try:
            await install_copy_probe(ddl, db.general)
            await require_empty()
            assert (
                await ddl.scalar(
                    text("SELECT COUNT(*) FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=:schema"),
                    {"schema": db.native},
                )
                == 0
            )
            await ddl.execute(text(f"CREATE DATABASE `{db.native}`"))
            with pytest.raises(MigrationError, match="not proven empty"):
                await require_empty()
            await install_copy_probe(ddl, db.general)
            with pytest.raises(MigrationError, match="not proven empty"):
                await require_empty()
            await ddl.execute(text(f"DROP DATABASE `{db.native}`"))
            await install_copy_probe(ddl, db.general)
            await require_empty()

            await ddl.execute(
                text(f"CREATE TABLE `{db.general}`.palimpsest_native_instances (id CHAR(36)) ENGINE=InnoDB")
            )
            with pytest.raises(MigrationError, match="not proven empty"):
                await require_empty()
            await install_copy_probe(ddl, db.general)
            with pytest.raises(MigrationError, match="not proven empty"):
                await require_empty()
            await ddl.execute(
                text(
                    f"CREATE TABLE `{db.general}`.palimpsest_native_resume_requests (project_id CHAR(32)) ENGINE=InnoDB"
                )
            )
            await install_copy_probe(ddl, db.general)
            await require_empty()
            await ddl.execute(
                text(
                    f"REVOKE SELECT (id) ON `{db.general}`.palimpsest_native_instances FROM 'palimpsest_native_probe_definer'@'%'"
                )
            )
            with pytest.raises(MigrationError, match="visibility is unavailable"):
                await require_empty()
            await install_copy_probe(ddl, db.general)
            await ddl.execute(text(f"REVOKE SHOW VIEW ON `{db.native}`.* FROM 'palimpsest_native_probe_definer'@'%'"))
            with pytest.raises(MigrationError, match="not proven empty"):
                await require_empty()
            await install_copy_probe(ddl, db.general)
            await ddl.execute(text(f"INSERT INTO `{db.general}`.palimpsest_native_instances VALUES (NULL)"))
            await ddl.commit()
            with pytest.raises(MigrationError, match="not proven empty"):
                await require_empty()
        finally:
            await ddl.execute(text(f"CREATE DATABASE IF NOT EXISTS `{db.native}`"))


@pytest.mark.asyncio
async def test_mariadb_copy_without_native_bootstrap_checks_destination_before_writes(
    native_mariadb, native_private_tmp_path, monkeypatch
):
    from test_migrate import create_database

    from palimpsest_hub import bootstrap
    from palimpsest_hub import migrate as migration
    from palimpsest_hub.config import DatabaseSettings

    db = native_mariadb
    destination = db.general + "_copy"
    runtime_source, runtime_destination = (db.engine(schema, "ordinary_hub") for schema in (db.general, destination))
    source_probe, destination_probe = (
        db.engine(schema, "palimpsest_native_inspector") for schema in (db.general, destination)
    )

    def url(engine):
        return engine.url.render_as_string(hide_password=False)

    checked = []

    async def observe_preflight(connection, inspector_url, *, destination=False):
        checked.append(connection.engine.url.database)
        await _require_no_native_state(connection, inspector_url, destination=destination)

    monkeypatch.setattr(migration, "_require_no_native_state", observe_preflight)

    async with db.root.connect() as ddl:
        await ddl.execute(text(f"DROP DATABASE `{db.native}`"))
        try:
            await ddl.execute(text(f"CREATE DATABASE `{destination}`"))
            await ddl.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{destination}`.* TO 'ordinary_hub'@'%'"))
            await create_database(url(db.engine(db.general)), with_rows=True)
            settings = DatabaseSettings(database_url=url(db.engine(destination)))
            monkeypatch.setattr(bootstrap, "get_settings", lambda: settings)
            await bootstrap.main()
            await install_copy_probe(ddl, db.general)
            await install_copy_probe(ddl, destination)
            await ddl.execute(
                text(
                    f"REVOKE EXECUTE ON PROCEDURE `{destination}`.palimpsest_native_migration_preflight "
                    "FROM 'palimpsest_native_inspector'@'%'"
                )
            )
            arguments = {
                "source_inspector_url": url(source_probe),
                "destination_inspector_url": url(destination_probe),
            }
            await ddl.execute(
                text(
                    f"REVOKE EXECUTE ON PROCEDURE `{db.general}`.palimpsest_native_migration_preflight "
                    "FROM 'palimpsest_native_inspector'@'%'"
                )
            )
            with pytest.raises(MigrationError, match="visibility is unavailable"):
                await migration.migrate(url(runtime_source), url(runtime_destination), **arguments)
            assert checked == [db.general]
            checked.clear()
            await install_copy_probe(ddl, db.general)
            with pytest.raises(MigrationError, match="visibility is unavailable"):
                await migration.migrate(url(runtime_source), url(runtime_destination), **arguments)
            assert checked == [db.general, destination]
            async with runtime_destination.connect() as connection:
                assert await connection.scalar(text("SELECT COUNT(*) FROM palimpsest_hub_layers")) == 0
            await runtime_destination.dispose()  # The proof rejects even an idle ordinary writer session.
            private = native_private_tmp_path

            def write(name, content):
                path = private / name
                raw = json.dumps(content).encode()
                path.touch(mode=0o600, exist_ok=True)
                path.write_bytes(raw)
                return str(path), hashlib.sha256(raw).hexdigest()

            inventory, inventory_digest = write(
                "isolated.json",
                {
                    "schema": "palimpsest.ordinary-copy-inventory.v1",
                    "mode": "isolated-bootstrap-destination",
                    "ordinary_database": destination,
                    "ordinary_user": "ordinary_hub",
                    "controllers": {},
                    "sql_endpoint": {"host": db.root.url.host, "port": db.root.url.port},
                },
            )
            barrier_document = {
                "controllers": [],
                "inventory_sha256": inventory_digest,
                "maintenance_barrier": True,
                "legacy_writers_excluded": True,
                "native_disabled": True,
                "expires_at": int(time.time()) + 300,
                "isolated_destination": True,
                "bootstrap_complete": True,
                "no_deployed_writers": True,
            }
            barrier, barrier_digest = write("barrier.json", barrier_document)
            probe, _ = write("probe.json", [])
            parser = argparse.ArgumentParser()
            add_parser(parser.add_subparsers(required=True))
            cli = [
                "native",
                "schema",
                "install-copy-probe",
                "--ordinary-database",
                destination,
                "--ordinary-user",
                "ordinary_hub",
                "--inventory-file",
                inventory,
                "--inventory-sha256",
                inventory_digest,
                "--barrier-file",
                barrier,
                "--barrier-sha256",
                barrier_digest,
                "--probe-file",
                probe,
                "--connection-file",
                str(private / "ddl.conf"),
            ]
            monkeypatch.setattr(
                native_state_connection, "native_engine", lambda path, *, account: db.engine(destination)
            )
            _, bad_digest = write("barrier.json", barrier_document | {"no_deployed_writers": False})
            with pytest.raises(CloudEnvError):
                await native_state_admin.run(parser.parse_args([*cli, "--barrier-sha256", bad_digest]))
            write("barrier.json", barrier_document)
            assert (await native_state_admin.run(parser.parse_args(cli)))["scope"] == "destination-only"
            checked.clear()
            with pytest.raises(MigrationError, match="copy direction"):
                await migration.migrate(
                    url(runtime_destination),
                    url(runtime_source),
                    source_inspector_url=url(destination_probe),
                    destination_inspector_url=url(source_probe),
                )
            assert checked == [destination]
            unavailable = runtime_source.url.set(port=1).render_as_string(hide_password=False)
            real_engine = migration.create_async_engine

            def reject_destination(target, **options):
                assert target != unavailable, "destination engine created before source probe succeeded"
                return real_engine(target, **options)

            checked.clear()
            with monkeypatch.context() as override:
                override.setattr(migration, "create_async_engine", reject_destination)
                with pytest.raises(MigrationError, match="copy direction"):
                    await migration.migrate(
                        url(runtime_destination), unavailable, source_inspector_url=url(destination_probe)
                    )
            assert checked == [destination]
            alias = "localhost" if runtime_destination.url.host != "localhost" else "127.0.0.1"
            aliased_destination = runtime_destination.url.set(host=alias).render_as_string(hide_password=False)
            aliased_inspector = destination_probe.url.set(host=alias).render_as_string(hide_password=False)
            with pytest.raises(MigrationError, match="reviewed SQL writer endpoint"):
                await migration.migrate(
                    url(runtime_source),
                    aliased_destination,
                    **(arguments | {"destination_inspector_url": aliased_inspector}),
                )
            with pytest.raises(MigrationError, match="reviewed SQL writer endpoint"):
                await migration.migrate(url(runtime_source), url(db.engine(destination)), **arguments)

            endpoints = (runtime_source.url, runtime_destination.url, source_probe.url, destination_probe.url)
            for option in ("init_command", "host", "read_default_file"):
                for position in range(len(endpoints)):
                    input_urls = [
                        (value.update_query_dict({option: "dummy"}) if index == position else value).render_as_string(
                            hide_password=False
                        )
                        for index, value in enumerate(endpoints)
                    ]
                    opened = []

                    def reject_unsafe_engine(target, *, denied_option=option, engines=opened, **options):
                        assert denied_option not in migration.make_url(target).query, (
                            "unsafe URL reached engine construction"
                        )
                        engines.append(target)
                        return real_engine(target, **options)

                    with monkeypatch.context() as override:
                        override.setattr(migration, "create_async_engine", reject_unsafe_engine)
                        with pytest.raises(MigrationError, match="unsupported MariaDB copy URL options"):
                            await migration.migrate(
                                *input_urls[:2],
                                source_inspector_url=input_urls[2],
                                destination_inspector_url=input_urls[3],
                                dry_run=True,
                            )
                    assert len(opened) == (2 if position in (1, 3) else 0)

            # Positive coverage for the URL guard only; the loopback fixture is not a TLS server.
            migration._validate_copy_urls(
                runtime_destination.url.update_query_dict({"ssl_ca": "/fixture/ca.pem", "ssl_check_hostname": "true"})
            )
            dry_run = await migration.migrate(url(runtime_source), url(runtime_destination), dry_run=True, **arguments)
            assert dry_run["palimpsest_hub_layers"] == 1
            async with runtime_destination.connect() as connection:
                assert await connection.scalar(text("SELECT COUNT(*) FROM palimpsest_hub_layers")) == 0
            result = await migration.migrate(url(runtime_source), url(runtime_destination), **arguments)
            assert result["palimpsest_hub_layers"] == 1
            async with runtime_destination.connect() as connection:
                assert await connection.scalar(text("SELECT COUNT(*) FROM palimpsest_hub_layers")) == 1
        finally:
            await runtime_destination.dispose()
            await ddl.execute(text(f"DROP DATABASE IF EXISTS `{destination}`"))
            await ddl.execute(text(f"CREATE DATABASE IF NOT EXISTS `{db.native}`"))


@pytest.mark.asyncio
async def test_mariadb_native_schema_and_migrator_privileges(monkeypatch, native_private_tmp_path, native_mariadb):
    root, general, native, engine = (
        native_mariadb.root,
        native_mariadb.general,
        native_mariadb.native,
        native_mariadb.engine,
    )
    ddl_engine = engine(native)
    with monkeypatch.context() as scoped:
        async with root.connect() as ddl:
            await ddl.execute(
                text(f"CREATE TABLE {general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
            )
            await ddl.execute(
                text(
                    f"CREATE TABLE {general}.palimpsest_native_instances (id CHAR(36) PRIMARY KEY, "
                    "project_id CHAR(32), created_by CHAR(32), request_id CHAR(36), request_digest CHAR(71), "
                    "profile VARCHAR(64), profile_digest CHAR(71), image_id CHAR(36), manifest_digest CHAR(71), "
                    "run_id VARCHAR(71), status VARCHAR(16), server_id CHAR(36), error_code VARCHAR(64), "
                    "created_at DATETIME(6), updated_at DATETIME(6), journal_json JSON, spec_json JSON) ENGINE=InnoDB"
                )
            )
            await ddl.execute(
                text(
                    f"CREATE TABLE {general}.palimpsest_native_resume_requests (project_id CHAR(32), "
                    "request_id CHAR(36), instance_id CHAR(36), request_digest CHAR(71), approval_digest CHAR(71), "
                    "created_at DATETIME(6), PRIMARY KEY (project_id,request_id)) ENGINE=InnoDB"
                )
            )
            await ddl.execute(text(f"USE {native}"))
            identity = await bootstrap_schema(ddl, general_database=general)
            await install_copy_probe(ddl, general)
            await grant_schema_projection(ddl)
            await install_grant_routine(ddl)
            await install_transition_routine(ddl)
            await install_hold_release(ddl)
            for name in ("palimpsest_native_op_alice", "palimpsest_native_op_bob"):
                await ddl.execute(text(f"GRANT {OPERATOR_ROLE} TO '{name}'@'%'"))
                await ddl.execute(text(f"SET DEFAULT ROLE {OPERATOR_ROLE} FOR '{name}'@'%'"))
            with pytest.raises(NativeStateError, match="already exists"):
                await bootstrap_schema(ddl, general_database=general)
            assert await ddl.scalar(text("SELECT installation_id FROM palimpsest_native_state_schema")) == identity
        api = engine(native, "palimpsest_native_api")
        inspector = engine(general, "palimpsest_native_inspector")
        ordinary = engine(general, "ordinary_hub")
        inspector_url = inspector.url.render_as_string(hide_password=False)
        await _assert_effective_privileges(native_mariadb, ddl_engine, api, inspector, ordinary)
        async with inspector.connect() as conn:
            assert tuple((await conn.execute(text("CALL palimpsest_native_migration_preflight()"))).one()) == (
                "native-copy-preflight-v3",
                general,
                "empty",
                "source-and-destination",
                None,
                None,
                None,
            )
            with pytest.raises(DBAPIError):
                await conn.execute(text("SELECT journal_json FROM palimpsest_native_instances"))
        async with api.connect() as conn:
            with pytest.raises(NativeStateError, match="not active"):
                await active_installation(conn)
            with pytest.raises(DBAPIError):
                await conn.execute(text("UPDATE palimpsest_native_state_schema SET custody_mode='sql_active'"))
        async with ordinary.connect() as conn:
            with pytest.raises(MigrationError, match="separate native"):
                await _require_no_native_state(conn, None)
            await _require_no_native_state(conn, inspector_url)
            with pytest.raises(DBAPIError):
                await conn.execute(text(f"SELECT singleton FROM {native}.palimpsest_native_state_schema"))
        historical, old_create, old_resume, old_image = map(str, (uuid4(), uuid4(), uuid4(), uuid4()))
        old_grant_digest = digest({"original": "grant"})
        async with root.connect() as ddl:
            await ddl.execute(
                text(f"INSERT INTO {general}.palimpsest_hub_published_images (id) VALUES (:id)"), {"id": old_image}
            )
            await ddl.execute(
                text(
                    f"INSERT INTO {general}.palimpsest_native_instances VALUES "
                    "(:id, :project, :user, :request, :digest, 'old', :digest, :image, :digest, 'native-legacy', "
                    "'deleted', NULL, NULL, UTC_TIMESTAMP(6), UTC_TIMESTAMP(6), '{\"keep\": 1}', :spec)"
                ),
                {
                    "id": historical,
                    "project": "a" * 32,
                    "user": "b" * 32,
                    "request": old_create,
                    "digest": old_grant_digest,
                    "image": old_image,
                    "spec": json.dumps({"request": {"name": "historical", "keep": False}}),
                },
            )
            await ddl.execute(
                text(
                    f"INSERT INTO {general}.palimpsest_native_resume_requests "
                    "VALUES (:project,:request,:id,:digest,:digest,UTC_TIMESTAMP(6))"
                ),
                {"project": "a" * 32, "request": old_resume, "id": historical, "digest": old_grant_digest},
            )
            await ddl.commit()
        async with ordinary.connect() as conn:
            with pytest.raises(MigrationError, match="not proven empty"):
                await _require_no_native_state(conn, inspector_url)
            assert await conn.scalar(text("SELECT journal_json FROM palimpsest_native_instances")) == '{"keep": 1}'
        async with ddl_engine.connect() as conn:
            history = await sql_history_inventory(conn, general)
            assert (history["instance_count"], history["resume_count"], history["nonterminal_count"]) == (1, 1, 0)
            receipt = str(uuid4())
            bound = {"import_id": receipt, "expected_digest": history["history_sha256"]}
            assert await import_sql_history(conn, general, **bound) == history
            assert await import_sql_history(conn, general, **bound) == history
            with pytest.raises(NativeStateError, match="another receipt"):
                await import_sql_history(conn, general, **(bound | {"import_id": str(uuid4())}))
        async with ordinary.connect() as conn:
            assert await conn.scalar(text("SELECT journal_json FROM palimpsest_native_instances")) == '{"keep": 1}'
            args = {"id": old_image, "replacement": str(uuid4())}
            await _denied(conn, "DELETE FROM palimpsest_hub_published_images WHERE id=:id", args, codes=(1451,))
            await _denied(
                conn, "UPDATE palimpsest_hub_published_images SET id=:replacement WHERE id=:id", args, codes=(1451,)
            )
            # Prove these statements work for an unreferenced row under the same runtime grant.
            await conn.execute(
                text("INSERT INTO palimpsest_hub_published_images VALUES (:id)"), {"id": args["replacement"]}
            )
            free = {"id": args["replacement"], "updated": str(uuid4())}
            updated = await conn.execute(
                text("UPDATE palimpsest_hub_published_images SET id=:updated WHERE id=:id"), free
            )
            assert updated.rowcount == 1
            deleted = await conn.execute(text("DELETE FROM palimpsest_hub_published_images WHERE id=:updated"), free)
            assert deleted.rowcount == 1
            assert await conn.scalar(text("SELECT id FROM palimpsest_hub_published_images")) == old_image
        async with ddl_engine.connect() as conn:
            rules = await conn.execute(
                text(
                    "SELECT DELETE_RULE, UPDATE_RULE FROM information_schema.REFERENTIAL_CONSTRAINTS "
                    "WHERE CONSTRAINT_SCHEMA=:schema AND CONSTRAINT_NAME='fk_native_publication'"
                ),
                {"schema": native},
            )
            assert rules.one() == ("RESTRICT", "RESTRICT")
        async with api.connect() as conn:
            assert (
                await conn.scalar(
                    text("SELECT image_id FROM palimpsest_native_instances WHERE id=:id"), {"id": historical}
                )
                == old_image
            )

        environment_id = str(uuid4())
        async with ddl_engine.begin() as ddl:
            await ddl.execute(
                text(
                    "INSERT INTO palimpsest_native_environments "
                    "(environment_id, marker, deployment_id, project_id, user_id, worker_id, share_id, export_path, "
                    "preparation_generation) "
                    "VALUES (:id, :marker, :deployment, :project, :actor, :worker, :share, '/immutable', 'generation-a')"
                ),
                {
                    "id": environment_id,
                    "marker": "c" * 32,
                    "deployment": str(uuid4()),
                    "project": "a" * 32,
                    "actor": "b" * 32,
                    "worker": str(uuid4()),
                    "share": str(uuid4()),
                },
            )
            preparation = {"source_package_sha256": "c" * 64, "probe_source_sha256": "d" * 64}
            await ddl.execute(
                text(
                    "INSERT INTO palimpsest_native_preparations "
                    "(environment_id, generation, credential_generation, preparation_digest, evidence_json, created_us) "
                    "VALUES (:id, 'generation-a', 'material-a', :digest, :evidence, 1)"
                ),
                {
                    "id": environment_id,
                    "digest": digest(preparation),
                    "evidence": json.dumps(
                        preparation
                        | {
                            "tls_validity": {
                                "ca_not_before_unix": int(time.time()) - 60,
                                "ca_not_after_unix": int(time.time()) + 30 * 86400,
                                "leaf_not_before_unix": int(time.time()) - 60,
                                "leaf_not_after_unix": int(time.time()) + 7 * 86400,
                            }
                        }
                    ),
                },
            )
        operator = engine(native, "palimpsest_native_admin")
        expiry = int(time.time()) + 600
        approval = {
            **preparation,
            "schema": SQL_GRANT_SCHEMA,
            "environment": environment_id,
            "project_id": "a" * 32,
            "user_id": "b" * 32,
            "grant_id": "approval-a",
            "preparation_generation": "generation-a",
            "expires_unix": expiry,
            "cleanup_expires_unix": expiry + 600,
            "actions": ["run", "cleanup"],
            "limits": {"cpu_servers": 1, "gpu_servers": 0, "ports": 1, "volumes": 1, "images": 1, "access_rules": 1},
            "source_digest": "sha256:" + "f" * 64,
            "flavors": {"cpu": str(uuid4()), "gpu": None},
            "boot_gib": 12,
            "max_seconds": 300,
            "max_gpu_seconds": 0,
            "cleanup_reserve_seconds": 60,
            "allow_retained": False,
            "allow_path_scoped_ceph": True,
        }

        async def operator_grant(action, document=None):
            return await grant_command(operator, action, environment_id, approval["grant_id"], str(uuid4()), document)

        registered = await operator_grant("register", approval)
        assert await operator_grant("register", approval) == registered
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await operator_grant("register", approval | {"expires_unix": expiry + 1})
        await operator_grant("select")
        await operator_grant("suspend")
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await operator_grant("select")
        await operator_grant("revoke")
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await operator_grant("suspend")
        async with operator.connect() as conn:
            with pytest.raises(DBAPIError):
                await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='eligible'"))
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await grant_command(api, "revoke", environment_id, approval["grant_id"], str(uuid4()))
        async with ddl_engine.connect() as conn:
            assert await conn.scalar(text("SELECT state FROM palimpsest_native_grant_usage")) == "revoked"
            assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_grant_events")) == 4
            assert (
                await conn.scalar(
                    text("SELECT actor FROM palimpsest_native_admin_receipts WHERE receipt_digest = :digest"),
                    {"digest": registered},
                )
                == "palimpsest_native_admin"
            )

        grant_id = "approval-b"
        await grant_command(
            operator, "register", environment_id, grant_id, str(uuid4()), approval | {"grant_id": grant_id}
        )
        instance_id, operation_id, owner = map(str, (uuid4(), uuid4(), uuid4()))
        act_digest = digest({"action": "activate"})
        synthetic = {
            "id": instance_id,
            "run": f"native-{uuid4().hex}",
            "op": operation_id,
            "owner": owner,
            "environment": environment_id,
            "project": "a" * 32,
            "user": "b" * 32,
            "grant": grant_id,
            "request": str(uuid4()),
            "image": str(uuid4()),
            "digest": act_digest,
        }
        async with ddl_engine.connect() as ddl:
            await install_key_routine(ddl)
        async with ddl_engine.begin() as ddl:
            await ddl.execute(
                text(f"INSERT INTO {general}.palimpsest_hub_published_images (id) VALUES (:id)"),
                {"id": synthetic["image"]},
            )
            await ddl.execute(
                text(
                    "INSERT INTO palimpsest_native_instances "
                    "(id, environment_id, preparation_generation, grant_id, run_id, project_id, created_by, "
                    "request_id, request_digest, profile, profile_digest, image_id, manifest_digest, display_name, "
                    "status, created_at, updated_at) VALUES (:id, :environment, 'generation-a', :grant, :run, :project, "
                    ":user, :request, :digest, 'native', :digest, :image, :digest, 'synthetic', 'creating', "
                    "UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))"
                ),
                synthetic,
            )
            await ddl.execute(
                text(
                    "INSERT INTO palimpsest_native_operations "
                    "(id, environment_id, fence, instance_id, owner_nonce, project_id, user_id, controller_id, "
                    "grant_id, action, intent_digest, phase, deadline_us) "
                    "VALUES (:op, :environment, 3, :id, :owner, :project, :user, 'controller-a', :grant, "
                    "'create', :digest, 'accepted', (UNIX_TIMESTAMP() + 120)*1000000)"
                ),
                synthetic,
            )
            await ddl.execute(
                text(
                    "UPDATE palimpsest_native_environments SET fence=3, operation_id=:op, state='owned' "
                    "WHERE environment_id=:environment"
                ),
                synthetic,
            )
            await ddl.execute(
                text(
                    "INSERT INTO palimpsest_native_admin_receipts "
                    "(receipt_id, installation_id, actor, action, receipt_digest, evidence_json, created_us) "
                    "VALUES (:id, :installation, 'synthetic', 'activate', :digest, '{}', 1)"
                ),
                {"id": str(uuid4()), "installation": identity, "digest": act_digest},
            )
            await ddl.execute(
                text(
                    "INSERT INTO palimpsest_native_journal_keys (epoch,key_id,activated_receipt_id) "
                    "SELECT 1,'fixture-key',receipt_id FROM palimpsest_native_admin_receipts WHERE receipt_digest=:digest"
                ),
                {"digest": act_digest},
            )
            await ddl.execute(
                text("UPDATE palimpsest_native_state_schema SET custody_mode='sql_active', activation_receipt=:digest"),
                {"digest": act_digest},
            )
        async with api.connect() as conn:
            assert await active_installation(conn) == identity

        @asynccontextmanager
        async def api_connection(_path, *, account):
            assert account == "palimpsest_native_api"
            async with api.connect() as connection:
                yield connection

        scoped.setattr(native_state_reads, "connection_scope", api_connection)
        scoped.setattr(native_state_runtime, "native_engine", lambda _path, *, account: api)
        keys = native_private_tmp_path / "journal"
        keys.mkdir(mode=0o700)
        key = keys / "fixture-key.key"
        key.touch(mode=0o600)
        key.write_bytes(b"ab" * 32)
        scoped.setattr(native_state_reads, "NATIVE_SECRETS", native_private_tmp_path)
        scoped.setattr(native_state_runtime, "NATIVE_SECRETS", native_private_tmp_path)
        settings = SimpleNamespace(
            palimpsest_hub_native_sql_enabled=True, palimpsest_hub_native_journal_active_key_id="fixture-key"
        )
        actor = {"project_id": "a" * 32, "user_id": "b" * 32}
        assert (await native_state_reads.get(settings, actor, historical))["status"] == "deleted"
        for request_id in (old_create, old_resume):
            with pytest.raises(HTTPException) as error:
                await native_state_runtime.mutate(settings, actor, "create", None, request={"request_id": request_id})
            assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await native_state_runtime.mutate(
                settings, actor, "resume", None, identity=historical, request={"request_id": old_resume}
            )
        assert error.value.status_code == 409
        fence = ExecutorFence(environment_id, operation_id, 3, owner, "controller-a", "b" * 32, "a" * 32)
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await transition(api, replace(fence, fence=2), "claim")
        await transition(api, fence, "claim")
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await transition(api, fence, "claim")

        evidence = native_private_tmp_path / "native-evidence"
        evidence.mkdir(mode=0o700)
        scoped.setattr(MountBinding, "verify", lambda self, directory, fd: None)
        spool = ReceiptSpool(evidence, MountBinding("8:1", "ext4", "/dev/rbd0", "/evidence"))
        provider_id = str(uuid4())
        provider_calls = []

        async def provider():
            provider_calls.append(provider_id)
            return provider_id, None

        async def sql_lost(engine, fence, step, **data):
            if step == "checkpoint":
                raise NativeStateError("synthetic transport loss")
            return await transition(engine, fence, step, **data)

        async def launch():
            return await dispatch_effect(
                api,
                fence,
                spool,
                installation=identity,
                sequence=1,
                action="port-create",
                binding=act_digest,
                provide=provider,
            )

        with monkeypatch.context() as outage:
            outage.setattr(native_state_effects, "transition", sql_lost)
            with pytest.raises(NativeStateError, match="synthetic transport loss"):
                await launch()
        (receipt,) = evidence.iterdir()
        assert json.loads(receipt.read_bytes())["resource_id"] == provider_id
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await launch()
        assert provider_calls == [provider_id]
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await settle_operation(api, fence, TerminalOutcome("deleted"))
        await transition(api, fence, "hold")
        async with ddl_engine.connect() as conn:
            assert await conn.scalar(text("SELECT state FROM palimpsest_native_effects")) == "armed"
            assert (
                await conn.scalar(
                    text("SELECT state FROM palimpsest_native_environments WHERE environment_id=:id"),
                    {"id": environment_id},
                )
                == "held"
            )

        alice = engine(native, "palimpsest_native_op_alice")
        bob = engine(native, "palimpsest_native_op_bob")
        for account in (api, operator, alice, bob):
            with pytest.raises(NativeStateError, match="acknowledgement"):
                await release_no_call_hold(
                    account, environment_id, operation_id, 3, str(uuid4()), act_digest, act_digest
                )
        for offset, (account, login) in enumerate(((alice, "alice"), (bob, "bob")), 4):
            new_id, new_op, new_request, release_id = map(str, (uuid4(), uuid4(), uuid4(), uuid4()))
            env = str(uuid4())
            pending = synthetic | {
                "id": new_id,
                "op": new_op,
                "request": new_request,
                "run": f"native-{uuid4().hex}",
                "environment": env,
                "original": environment_id,
                "marker": uuid4().hex,
                "worker": str(uuid4()),
                "share": str(uuid4()),
                "fence": offset,
            }
            async with ddl_engine.begin() as ddl:
                await ddl.execute(
                    text(
                        "INSERT INTO palimpsest_native_environments (environment_id,marker,deployment_id,project_id,"
                        "user_id,worker_id,share_id,export_path,preparation_generation,grant_id,operation_id,fence,state) "
                        "SELECT :environment,:marker,deployment_id,project_id,user_id,:worker,:share,export_path,"
                        "preparation_generation,:grant,:op,:fence,'held' FROM palimpsest_native_environments "
                        "WHERE environment_id=:original"
                    ),
                    pending,
                )
                await ddl.execute(
                    text(
                        "INSERT INTO palimpsest_native_preparations (environment_id,generation,credential_generation,"
                        "preparation_digest,evidence_json,created_us) "
                        "SELECT :environment,generation,credential_generation,preparation_digest,evidence_json,created_us "
                        "FROM palimpsest_native_preparations WHERE environment_id=:original"
                    ),
                    pending,
                )
                await ddl.execute(
                    text(
                        "INSERT INTO palimpsest_native_grants (environment_id,grant_id,digest,approval_json,expires_us,"
                        "cleanup_expires_us) SELECT :environment,grant_id,digest,approval_json,expires_us,"
                        "cleanup_expires_us FROM palimpsest_native_grants WHERE environment_id=:original AND grant_id=:grant"
                    ),
                    pending,
                )
                await ddl.execute(
                    text(
                        "INSERT INTO palimpsest_native_grant_usage (environment_id,grant_id,state,usage_json) "
                        "VALUES (:environment,:grant,'eligible','{}')"
                    ),
                    pending,
                )
                await ddl.execute(
                    text(
                        "INSERT INTO palimpsest_native_instances "
                        "(id, environment_id, preparation_generation, grant_id, run_id, project_id, created_by, "
                        "request_id, request_digest, profile, profile_digest, image_id, manifest_digest, display_name, "
                        "status, created_at, updated_at) VALUES (:id, :environment, 'generation-a', :grant, :run, :project, "
                        ":user, :request, :digest, 'native', :digest, :image, :digest, 'synthetic', 'held', "
                        "UTC_TIMESTAMP(6), UTC_TIMESTAMP(6))"
                    ),
                    pending,
                )
                await ddl.execute(
                    text(
                        "INSERT INTO palimpsest_native_operations "
                        "(id, environment_id, fence, instance_id, owner_nonce, project_id, user_id, controller_id, "
                        "grant_id, action, intent_digest, phase, deadline_us) "
                        "VALUES (:op, :environment, :fence, :id, :owner, :project, :user, 'controller-a', :grant, "
                        "'create', :digest, 'held', 1)"
                    ),
                    pending,
                )
            result = await release_no_call_hold(account, env, new_op, offset, release_id, act_digest, act_digest)
            replay = await release_no_call_hold(account, env, new_op, offset, release_id, act_digest, act_digest)
            assert replay == result
            async with ddl_engine.connect() as verify:
                receipt = (
                    await verify.execute(
                        text("SELECT actor, evidence_json FROM palimpsest_native_admin_receipts WHERE receipt_id=:id"),
                        {"id": release_id},
                    )
                ).one()
                assert receipt.actor == f"palimpsest_native_op_{login}"
                assert json.loads(receipt.evidence_json)["minimum_retention_days"] == 90

        calls = 0

        async def increment(conn):
            nonlocal calls
            calls += 1
            await conn.execute(text("UPDATE palimpsest_native_admission_mutex SET revision = revision + 1"))
            return await conn.scalar(text("SELECT revision FROM palimpsest_native_admission_mutex"))

        commit = AsyncConnection.commit

        async def rejected_once(conn):
            if calls == 1:
                await conn.rollback()
                raise DBAPIError(None, None, Exception(1213, "synthetic certification abort"))
            await commit(conn)

        scoped.setattr(AsyncConnection, "commit", rejected_once)
        assert await acknowledged_transaction(ddl_engine, increment) == 1
        assert calls == 2

        async def lost_acknowledgement(conn):
            await commit(conn)
            raise DBAPIError(None, None, Exception(2013, "synthetic lost acknowledgement"), connection_invalidated=True)

        scoped.setattr(AsyncConnection, "commit", lost_acknowledgement)
        with pytest.raises(UnknownNativeCommit, match="acknowledgement"):
            await acknowledged_transaction(ddl_engine, increment)
        assert calls == 3
        async with ddl_engine.connect() as conn:
            assert await conn.scalar(text("SELECT revision FROM palimpsest_native_admission_mutex")) == 2
