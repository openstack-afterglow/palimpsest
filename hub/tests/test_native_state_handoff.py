from __future__ import annotations

import hashlib
import json
import subprocess
import time
from uuid import uuid4

import pytest
from palimpsest_local.cloud_env import HANDOFF_SCHEMA, SCHEMA, WORKER_SCRATCH, CloudEnv, CloudEnvError
from palimpsest_local.nova_native_cloud import GRANT_SCHEMA, KINDS, RUN_SCHEMA
from palimpsest_local.nova_native_cloud import _digest as legacy_digest
from sqlalchemy import text

from palimpsest_hub.native_state_schema import bootstrap_schema
from palimpsest_hub.services import native_state_import as handoff
from palimpsest_hub.services.native_state_activation import activate_enrollment
from palimpsest_hub.services.native_state_connection import (
    NATIVE_ADMIN,
    NativeStateError,
    UnknownNativeCommit,
    active_installation,
)
from palimpsest_hub.services.native_state_grants import SQL_GRANT_SCHEMA, grant_command, install_grant_routine


def _mirror(approval_digest, *, cpu=0, gpu=0, seconds=0):
    return {
        "legacy-grant": {
            "digest": approval_digest,
            "used": {**dict.fromkeys(KINDS, cpu + gpu), "cpu_servers": cpu, "gpu_servers": gpu},
            "gpu_seconds": seconds,
        }
    }


def _run(number, phase="gpu"):
    run_id = f"native-{number:032x}"
    return run_id, {
        "schema": RUN_SCHEMA,
        "run_id": run_id,
        "phase": phase,
        "status": "cleaned",
        "grant_id": "legacy-grant",
        "allocation_seconds": 40,
        "boot_gib": 8,
        "outcome": "success",
        "source_digest": "sha256:" + "a" * 64,
    }


def test_floors_reconcile_unique_charges_and_cumulative_mirrors():
    approval = "sha256:" + "b" * 64
    older = _mirror(approval, gpu=1, seconds=40)
    newer = _mirror(approval, cpu=2, gpu=1, seconds=60)
    run = _run(1)
    entries = handoff._floors([older, newer, newer], [run, run, _run(2)])
    floor = entries["legacy-grant"]["floor"]
    assert floor == {
        **dict.fromkeys(KINDS, 3),
        "cpu_servers": 2,
        "gpu_servers": 2,
        "gpu_seconds": 80,
    }
    assert entries == handoff._floors([newer, older], [_run(2), run])
    with pytest.raises(NativeStateError, match="incomparable"):
        handoff._floors([_mirror(approval, cpu=1), _mirror(approval, gpu=2, seconds=100)], [])
    with pytest.raises(NativeStateError, match="identity collision"):
        handoff._floors([older, _mirror("sha256:" + "c" * 64, gpu=1, seconds=40)], [])
    with pytest.raises(NativeStateError, match="divergent"):
        handoff._floors([older], [run, (run[0], run[1] | {"allocation_seconds": 41})])
    with pytest.raises(NativeStateError, match="nonterminal"):
        handoff._floors([older], [(run[0], run[1] | {"status": "retained"})])


def _file(path, data):
    path.touch(mode=0o600)
    path.write_bytes(data)
    return path


def _json(path, value):
    return _file(path, json.dumps(value, sort_keys=True).encode())


@pytest.mark.asyncio
async def test_mariadb_enrollment_replays_reservation_tombstone_retirement_and_completion(
    native_mariadb,
    native_private_tmp_path,
    monkeypatch,
):
    general = native_mariadb.general
    engine = native_mariadb.engine(native_mariadb.native)
    directory = native_private_tmp_path / "candidate"
    archive = native_private_tmp_path / "sealed"
    operator = native_private_tmp_path / "operator"
    for path in (directory, archive, operator):
        path.mkdir(mode=0o700)
    _file(directory / "operation.lock", b"")
    key = directory / "id_ed25519"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
    address, fixed = "192.0.2.3", "10.0.0.3"
    _file(directory / "known_hosts", f"{address} {public}\n".encode())
    old_key = _file(operator / "worker-ssh.key", key.read_bytes())
    marker, project, user = "1" * 32, "2" * 32, "3" * 32
    source, package, probe = "sha256:" + "a" * 64, "b" * 64, "c" * 64
    preparation_path = f"{WORKER_SCRATCH}/native-{marker}"
    grant = _json(
        operator / "legacy-grant.json",
        {
            "schema": GRANT_SCHEMA,
            "grant_id": "legacy-grant",
            "project_id": project,
            "environment": directory.name,
            "expires_unix": 1700000000,
            "cleanup_expires_unix": 1700000060,
            "actions": ["prepare", "run", "cleanup"],
            "source_package_sha256": package,
            "probe_source_sha256": probe,
            "source_digest": source,
        },
    )
    approval = legacy_digest(json.loads(grant.read_bytes()))
    worker, port, share = (str(uuid4()) for _ in range(3))

    def owned(identity, **fields):
        return {"id": identity, "project_id": project, "status": "confirmed", **fields}

    run = _run(1, "cpu")
    standalone = _json(
        directory / "state.json",
        {
            "schema": SCHEMA,
            "name": directory.name,
            "marker": marker,
            "project_id": project,
            "user_id": user,
            "worker_ready": True,
            "worker_package_sha256": package,
            "network_id": str(uuid4()),
            "resources": {
                "servers": {"worker": owned(worker, address=address)},
                "shares": {"layers": owned(share, export="192.0.2.1:6789:/volumes/legacy")},
                "access_rules": {
                    "worker": owned(str(uuid4()), share_id=share, level="rw", access_to=f"pal-{marker[:12]}-worker")
                },
                "floating_ips": {"worker": owned(str(uuid4()), address=address, server_id=worker, port_id=port)},
                "keypairs": {"env": owned("legacy-key", name="legacy-key", user_id=user, public_key=public)},
                "security_groups": {"env": owned(str(uuid4()))},
            },
            "native": {
                "runs": dict([run]),
                "grants": _mirror(approval, cpu=1),
                "preparation": {
                    "status": "prepared",
                    "grant_id": "legacy-grant",
                    "service_started": True,
                    "service_start_intent": True,
                    "worker_tls_fingerprints": {"ca.pem": "d" * 64, "server.pem": "e" * 64},
                    "package_sha256": package,
                    "runtime_sha256": "f" * 64,
                    "probe_sha256": "0" * 64,
                    "probe_glibc_max": "2.34",
                    "probe_source_sha256": probe,
                    "source_digest": source,
                    "remote": preparation_path,
                    "service_unit": f"palimpsest-native-{marker}.service",
                    "probe_path": preparation_path + "/cuda-probe",
                    "config": {
                        "start_service": True,
                        "dns": ["192.0.2.53"],
                        "bundle_path": "/opt/bundle",
                        "runtime_script_path": preparation_path + "/nova_ceph_boot.py",
                    },
                },
            },
        },
    )
    original_state = standalone.read_bytes()
    snapshot_digest = "sha256:" + hashlib.sha256(original_state).hexdigest()
    legacy_scope = legacy_digest({"root": str(directory.parent), "environment": directory.name})
    journal = json.dumps({"run": run[1], "resources": {}, "grant": _mirror(approval, cpu=3)})
    image = str(uuid4())
    async with engine.connect() as conn:
        await conn.execute(
            text(f"CREATE TABLE {general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
        )
        await conn.execute(
            text(
                f"CREATE TABLE {general}.palimpsest_native_instances (id CHAR(36) PRIMARY KEY, "
                "project_id CHAR(32), created_by CHAR(32), request_id CHAR(36), request_digest CHAR(71), "
                "profile VARCHAR(64), profile_digest CHAR(71), image_id CHAR(36), manifest_digest CHAR(71), "
                "run_id VARCHAR(71), status VARCHAR(16), server_id CHAR(36), error_code VARCHAR(64), "
                "created_at DATETIME(6), updated_at DATETIME(6), journal_json JSON, spec_json JSON, "
                "environment_digest CHAR(71)) ENGINE=InnoDB"
            )
        )
        await conn.execute(
            text(
                f"CREATE TABLE {general}.palimpsest_native_resume_requests (project_id CHAR(32), request_id CHAR(36), "
                "instance_id CHAR(36), request_digest CHAR(71), approval_digest CHAR(71), created_at DATETIME(6), "
                "PRIMARY KEY (project_id,request_id)) ENGINE=InnoDB"
            )
        )
        installation_id = await bootstrap_schema(conn, general_database=general)
        await install_grant_routine(conn)
        await conn.execute(text(f"INSERT INTO {general}.palimpsest_hub_published_images VALUES (:id)"), {"id": image})
        await conn.execute(
            text(
                f"INSERT INTO {general}.palimpsest_native_instances VALUES "
                "(:id,:project,:user,:request,:digest,'older',:digest,:image,:digest,:run,'deleted',NULL,NULL,"
                "UTC_TIMESTAMP(6),UTC_TIMESTAMP(6),:journal,:spec,:scope)"
            ),
            {
                "id": str(uuid4()),
                "project": project,
                "user": user,
                "request": str(uuid4()),
                "digest": source,
                "image": image,
                "run": run[0],
                "journal": journal,
                "scope": legacy_scope,
                "spec": json.dumps({"request": {"name": "older", "keep": False}}),
            },
        )
        await conn.commit()
        history = await handoff.sql_history_inventory(conn, general)
        await handoff.import_sql_history(
            conn, general, import_id=str(uuid4()), expected_digest=history["history_sha256"]
        )

    reviewed = _json(
        operator / "enrollment.json",
        {
            "schema": "palimpsest.native-enrollment.v1",
            "snapshot_digest": snapshot_digest,
            "sql_history_digest": history["history_sha256"],
            "deployment_id": str(uuid4()),
            "credential_generation": "credential-a",
            "preparation_generation": "prepared-a",
            "worker_fixed_address": fixed,
            "worker_port_id": port,
            "archive_directory": str(archive),
            "grant_files": [str(grant)],
            "worker_key_copies": [str(old_key)],
            "verified_binding_digest": source,
            "drain_evidence_digest": source,
        },
    )
    environment_id, import_id = str(uuid4()), str(uuid4())
    args = {
        "directory": directory,
        "enrollment_path": reviewed,
        "expected_digest": "sha256:" + hashlib.sha256(reviewed.read_bytes()).hexdigest(),
        "environment_id": environment_id,
        "import_id": import_id,
    }

    async def enroll(**overrides):
        async with engine.connect() as conn:
            return await handoff.import_enrollment(conn, general, **(args | overrides))

    finish = handoff._finish_receipt
    publish = handoff.LegacySnapshot._publish_handoff
    archive_input = handoff._archive_input

    async def lose_ack(conn, installation, receipt_id, action, evidence):
        await finish(conn, installation, receipt_id, action, evidence)
        raise UnknownNativeCommit("test: lost commit acknowledgement")

    def lose_tombstone_ack(snapshot, **kwargs):
        publish(snapshot, **kwargs)
        raise OSError("test: interrupted after tombstone publication")

    def lose_retirement_ack(*args):
        archive_input(*args)
        raise OSError("test: interrupted after first credential retirement")

    try:
        hold = directory / "hub-sql-hold.json"
        hold.symlink_to("missing")
        with pytest.raises(NativeStateError, match="HOLD"):
            await enroll()
        hold.unlink()
        unknown = _file(directory / "unreviewed.json", b"{}")
        with pytest.raises(NativeStateError, match="unreviewed local files"):
            await enroll()
        unknown.unlink()
        with monkeypatch.context() as scoped:
            scoped.setattr(handoff, "_finish_receipt", lose_ack)
            with pytest.raises(UnknownNativeCommit):
                await enroll()
        assert (
            standalone.read_bytes() == original_state
            and key.exists()
            and grant.exists()
            and not list(archive.iterdir())
        )
        _file(archive / "legacy-state.json.pending", b"partial write")
        _file(directory / "state.json.pending", b"partial tombstone")
        with monkeypatch.context() as scoped:
            scoped.setattr(handoff.LegacySnapshot, "_publish_handoff", lose_tombstone_ack)
            with pytest.raises(OSError, match="tombstone"):
                await enroll()
        assert (archive / "legacy-state.json").read_bytes() == original_state
        assert json.loads(standalone.read_bytes())["schema"] == HANDOFF_SCHEMA
        with pytest.raises(CloudEnvError, match="handed off"):
            CloudEnv(directory.name, root=directory.parent)
        assert json.loads(standalone.read_bytes()).get("name") != directory.name
        with pytest.raises(NativeStateError, match="tombstone|archive contains unexpected files"):
            await enroll(import_id=str(uuid4()))
        with monkeypatch.context() as scoped:
            scoped.setattr(handoff, "_archive_input", lose_retirement_ack)
            with pytest.raises(OSError, match="credential"):
                await enroll()
        assert not grant.exists() and key.exists() and old_key.exists()
        with monkeypatch.context() as scoped:
            scoped.setattr(handoff, "_finish_receipt", lose_ack)
            with pytest.raises(UnknownNativeCommit):
                await enroll()
        completed = await enroll()
        assert await enroll() == completed
        assert not grant.exists() and not key.exists() and not old_key.exists()
        assert set(p.name for p in archive.iterdir()) == {
            "legacy-state.json",
            "worker.key",
            "worker-0.key",
            "grant-0.json",
        }
        _file(key, (archive / "worker.key").read_bytes())
        with pytest.raises(NativeStateError, match="custody"):
            await enroll()
        key.unlink()
        tombstone = standalone.read_bytes()
        standalone.write_bytes(original_state)
        with pytest.raises(NativeStateError, match="reviewed enrollment"):
            await enroll()
        standalone.write_bytes(tombstone)
        async with engine.connect() as conn:
            assert await conn.scalar(text("SELECT custody_mode FROM palimpsest_native_state_schema")) == "importing"
            assert await conn.scalar(text("SELECT state FROM palimpsest_native_environments")) == "disabled"
            assert await conn.scalar(text("SELECT state FROM palimpsest_native_grant_usage")) == "historical"
            usage = json.loads(await conn.scalar(text("SELECT usage_json FROM palimpsest_native_grant_usage")))
            assert usage["cpu_servers"] == 3 and usage["ports"] == 3 and usage["gpu_seconds"] == 0
            charges = usage["historical_charges"]
            assert list(charges) == [run[0]] and charges[run[0]]["allocation_seconds"] == 40
            assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_admin_receipts")) == 3
            assert await conn.scalar(text(f"SELECT journal_json FROM {general}.palimpsest_native_instances")) == journal

        controllers = ("controller1", "controller2", "controller3")
        export = "192.0.2.1:6789:/volumes/legacy"
        publication = {
            "kind": "manila-namespace-v1",
            "root": "/mnt/native-publication",
            "share_id": share,
            "export": export,
            "fs_name": "cephfs",
            "data_pool": "cephfs-data",
        }
        qualification = _json(
            operator / "qualification.json",
            {
                "schema": "palimpsest.native-activation.v1",
                "installation_id": installation_id,
                "controllers": list(controllers),
                "publication": publication,
                "proofs": dict.fromkeys(
                    (
                        "candidate_release",
                        "three_controller_qualification",
                        "writer_fencing",
                        "publication_mount",
                        "namespace_layout",
                        "paired_backup",
                        "legacy_key_grant_exclusion",
                    ),
                    source,
                ),
                "profiles": {
                    "candidate": {
                        "directory": str(directory),
                        "handoff_receipt_id": completed["receipt_id"],
                        "profile": {
                            "enabled": True,
                            "environment_id": environment_id,
                            "preparation_generation": "prepared-a",
                            "credentials_generation": "credential-a",
                            "project_id": project,
                            "user_id": user,
                            "share_id": share,
                            "export": export,
                            "manifest_digest": source,
                            "publication_root": publication["root"],
                            "ceph_fs_name": publication["fs_name"],
                            "ceph_data_pool": publication["data_pool"],
                            "ceph_issuer_client": "client.fixture",
                        },
                    }
                },
            },
        )
        activation_id = str(uuid4())
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_journal_keys (epoch,key_id,activated_receipt_id) "
                    "SELECT 1,'fixture-key',receipt_id FROM palimpsest_native_admin_receipts "
                    "WHERE action='complete-handoff' AND environment_id=:environment"
                ),
                {"environment": environment_id},
            )

        async def activate():
            async with engine.connect() as conn:
                return await activate_enrollment(
                    conn,
                    general,
                    qualification_path=qualification,
                    controllers=controllers,
                    receipt_id=activation_id,
                    expected_digest="sha256:" + hashlib.sha256(qualification.read_bytes()).hexdigest(),
                )

        admin = native_mariadb.engine(native_mariadb.native, NATIVE_ADMIN)
        expiry = int(time.time()) + 600
        fresh = {
            "schema": SQL_GRANT_SCHEMA,
            "environment": environment_id,
            "project_id": project,
            "user_id": user,
            "grant_id": "sql-grant",
            "preparation_generation": "prepared-a",
            "source_package_sha256": package,
            "probe_source_sha256": probe,
            "expires_unix": expiry,
            "cleanup_expires_unix": expiry + 600,
            "actions": ["run", "cleanup"],
            "limits": {**dict.fromkeys(KINDS, 1), "cpu_servers": 1, "gpu_servers": 0},
            "source_digest": source,
            "flavors": {"cpu": str(uuid4()), "gpu": None},
            "boot_gib": 12,
            "max_seconds": 300,
            "max_gpu_seconds": 0,
            "cleanup_reserve_seconds": 60,
            "allow_retained": False,
            "allow_path_scoped_ceph": True,
        }
        try:
            with pytest.raises(NativeStateError, match="lacks certificate validity evidence"):
                await grant_command(admin, "register", environment_id, "sql-grant", str(uuid4()), fresh)
        finally:
            await admin.dispose()
        async with engine.begin() as conn:
            await conn.execute(
                text(f"UPDATE {general}.palimpsest_native_instances SET environment_digest=:scope"),
                {"scope": "sha256:" + "f" * 64},
            )
        with pytest.raises(NativeStateError, match="unattributed"):
            await activate()
        async with engine.begin() as conn:
            await conn.execute(
                text(f"UPDATE {general}.palimpsest_native_instances SET environment_digest=:scope"),
                {"scope": legacy_scope},
            )
            expiry_us = (int(time.time()) + 600) * 1000000
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_grants "
                    "(environment_id,grant_id,digest,approval_json,expires_us,cleanup_expires_us) "
                    "VALUES (:environment,'open-grant',:digest,'{}',:expires,:cleanup)"
                ),
                {"environment": environment_id, "digest": source, "expires": expiry_us, "cleanup": expiry_us + 1},
            )
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_grant_usage (environment_id,grant_id,state,usage_json) "
                    "VALUES (:environment,'open-grant','eligible','{}')"
                ),
                {"environment": environment_id},
            )
            await conn.execute(text("UPDATE palimpsest_native_environments SET grant_id='open-grant'"))
        with pytest.raises(NativeStateError, match="open selected SQL grant"):
            await activate()
        async with engine.begin() as conn:
            await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='suspended'"))
        activation = await activate()
        assert await activate() == activation
        async with engine.connect() as conn:
            assert await active_installation(conn) == installation_id
            assert await conn.scalar(text("SELECT state FROM palimpsest_native_environments")) == "ready"
            assert await conn.scalar(text("SELECT grant_id FROM palimpsest_native_environments")) == "open-grant"
            assert (
                await conn.execute(
                    text(
                        "SELECT environment_id, profile_alias, profile_digest, manifest_digest, image_id, receipt_digest, revision "
                        "FROM palimpsest_native_bindings"
                    )
                )
            ).one() == (
                environment_id,
                "candidate",
                activation["profiles"]["candidate"],
                source,
                None,
                activation["receipt_digest"],
                0,
            )
    finally:
        await engine.dispose()
