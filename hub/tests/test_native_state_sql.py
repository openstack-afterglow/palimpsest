from __future__ import annotations

import fcntl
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
from palimpsest_local.nova_native_cloud import _digest as legacy_digest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from palimpsest_hub.api import native_instances as routes
from palimpsest_hub.migrate import MigrationError, _require_no_native_state
from palimpsest_hub.native_state_schema import bootstrap_schema, grant_schema_projection, install_copy_probe
from palimpsest_hub.services import native_state_effects, native_state_reads
from palimpsest_hub.services.native_state_connection import (
    NativeStateError,
    UnknownNativeCommit,
    acknowledged_transaction,
    active_installation,
)
from palimpsest_hub.services.native_state_effects import (
    ExecutorFence,
    dispatch_effect,
    install_transition_routine,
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


def test_receipt_spool_is_immutable_and_secret_free(tmp_path, monkeypatch):
    path = tmp_path.resolve() / "evidence"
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


def test_legacy_inventory_digest_and_locked_handoff(tmp_path):
    env = tmp_path.resolve() / "native"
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
    for dependency in (routes._instance_controller, routes._legacy_inventory, routes._legacy_writer):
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


@pytest.mark.asyncio
async def test_mariadb_native_schema_and_migrator_privileges(monkeypatch, tmp_path):
    root_url = os.environ.get("PALIMPSEST_NATIVE_TEST_SQL_URL")
    if not root_url:
        pytest.skip("requires a disposable MariaDB instance")
    parsed = make_url(root_url)
    assert parsed.drivername == "mysql+asyncmy" and parsed.host == "127.0.0.1" and parsed.database is None
    root = create_async_engine(root_url)
    general = "hub_copy_probe"
    native = "palimpsest_native"
    accounts = (
        "palimpsest_native_api",
        "palimpsest_native_admin",
        "palimpsest_native_inner_definer",
        "palimpsest_native_inspector",
        "palimpsest_native_op_alice",
        "palimpsest_native_op_bob",
        "palimpsest_native_probe_definer",
        "ordinary_hub",
    )
    engines = [root]

    ddl_engine = create_async_engine(parsed.set(database=native))
    engines.append(ddl_engine)

    def engine(db, user):
        result = create_async_engine(make_url(root_url).set(database=db, username=user, password="synthetic-test"))
        engines.append(result)
        return result

    try:
        async with root.connect() as ddl:
            await ddl.execute(text(f"CREATE DATABASE {general}"))
            await ddl.execute(text(f"CREATE DATABASE {native}"))
            await ddl.execute(
                text(f"CREATE TABLE {general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
            )
            for name in accounts:
                lock = " ACCOUNT LOCK" if name.endswith("definer") else ""
                await ddl.execute(text(f"CREATE USER '{name}'@'%' IDENTIFIED BY 'synthetic-test'{lock}"))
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
            await ddl.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {general}.* TO 'ordinary_hub'@'%'"))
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
        async with inspector.connect() as conn:
            assert tuple((await conn.execute(text("CALL palimpsest_native_migration_preflight()"))).one()) == (
                "native-copy-preflight-v1",
                general,
                "empty",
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
            with pytest.raises(DBAPIError):
                await conn.execute(text("DELETE FROM palimpsest_hub_published_images WHERE id=:id"), {"id": old_image})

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
                {"id": environment_id, "digest": digest(preparation), "evidence": json.dumps(preparation)},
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

        monkeypatch.setattr(native_state_reads, "connection_scope", api_connection)
        settings = SimpleNamespace(palimpsest_hub_native_sql_enabled=True)
        actor = {"project_id": "a" * 32, "user_id": "b" * 32}
        assert (await native_state_reads.get(settings, actor, historical))["status"] == "deleted"
        for request_id in (old_create, old_resume):
            with pytest.raises(HTTPException) as error:
                await native_state_reads.replay_create(settings, actor, {"request_id": request_id})
            assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await native_state_reads.replay_resume(settings, actor, historical, {"request_id": old_resume})
        assert error.value.status_code == 409
        fence = ExecutorFence(environment_id, operation_id, 3, owner, "controller-a", "b" * 32, "a" * 32)
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await transition(api, replace(fence, fence=2), "claim")
        await transition(api, fence, "claim")
        with pytest.raises(NativeStateError, match="acknowledgement"):
            await transition(api, fence, "claim")

        evidence = tmp_path.resolve() / "native-evidence"
        evidence.mkdir(mode=0o700)
        monkeypatch.setattr(MountBinding, "verify", lambda self, directory, fd: None)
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
            await transition(api, fence, "stage", receipt=act_digest)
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

        monkeypatch.setattr(AsyncConnection, "commit", rejected_once)
        assert await acknowledged_transaction(ddl_engine, increment) == 1
        assert calls == 2

        async def lost_acknowledgement(conn):
            await commit(conn)
            raise DBAPIError(None, None, Exception(2013, "synthetic lost acknowledgement"), connection_invalidated=True)

        monkeypatch.setattr(AsyncConnection, "commit", lost_acknowledgement)
        with pytest.raises(UnknownNativeCommit, match="acknowledgement"):
            await acknowledged_transaction(ddl_engine, increment)
        assert calls == 3
        async with ddl_engine.connect() as conn:
            assert await conn.scalar(text("SELECT revision FROM palimpsest_native_admission_mutex")) == 2
    finally:
        for item in engines:
            await item.dispose()
