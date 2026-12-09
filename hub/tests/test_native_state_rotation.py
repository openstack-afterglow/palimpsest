from __future__ import annotations

import hashlib
import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from palimpsest_local.nova_native_cloud import PACKAGE_ROTATION_SCHEMA, TLS_ROTATION_SCHEMA
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from palimpsest_hub.config import NativeSQLProfile
from palimpsest_hub.native_state_schema import bootstrap_schema, grant_schema_projection
from palimpsest_hub.services.native_state_connection import NATIVE_ADMIN, NATIVE_API, NativeStateError
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_grants import NativeGrantBindingError
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE
from palimpsest_hub.services.native_state_rotation import (
    install_rotation_routines,
    preparation_evidence,
    rotate_preparation,
    upgrade_rotation_routines,
)

_ALICE = "palimpsest_native_op_alice"
_BOB = "palimpsest_native_op_bob"


def _uuid():
    return str(uuid4())


def _private(path, value):
    raw = canonical_json(value) + b"\n"
    path.write_bytes(raw)
    path.chmod(0o600)
    return "sha256:" + hashlib.sha256(raw).hexdigest()


@pytest.fixture
async def rotation(native_mariadb, native_private_tmp_path):
    db = native_mariadb
    ddl = db.engine(db.native)
    env, worker, port, share, deployment, image = (_uuid() for _ in range(6))
    project, user, marker = (uuid4().hex for _ in range(3))
    environment = dict(
        marker=marker,
        deployment_id=deployment,
        project_id=project,
        user_id=user,
        worker_id=worker,
        share_id=share,
        export_path="192.0.2.1:6789:/volumes/share",
        legacy_path_digest=digest("legacy"),
        preparation_generation="p1",
    )
    previous = {
        "worker_fixed_address": "192.0.2.30",
        "worker_port_id": port,
        "worker_tls_fingerprints": {"ca.pem": "a" * 64, "server.pem": "b" * 64},
        "retained_preparation_fact": "unchanged",
        "package_sha256": "1" * 64,
        "source_package_sha256": "1" * 64,
    }
    preparation = digest({"environment": environment, "preparation": previous, "credential_generation": "c1"})
    profile = NativeSQLProfile(
        enabled=True,
        environment_id=env,
        preparation_generation="p1",
        credentials_generation="c1",
        project_id=project,
        user_id=user,
        share_id=share,
        export=environment["export_path"],
        manifest_digest=digest("image"),
        publication_root="/srv/native",
        ceph_fs_name="cephfs",
        ceph_data_pool="data",
        ceph_issuer_client="client.issuer",
    ).model_dump(mode="json")
    now = int(time.time())
    evidence = {
        "schema": TLS_ROTATION_SCHEMA,
        "environment_id": env,
        "worker_id": worker,
        "worker_port_id": port,
        "worker_fixed_address": previous["worker_fixed_address"],
        "previous_preparation_digest": preparation,
        "previous_generation": "p1",
        "generation": "p2",
        "credential_generation": "c2",
        "installed_unix": now - 1,
        "worker_tls_fingerprints": {"ca.pem": "c" * 64, "server.pem": "d" * 64},
        "tls_validity": {
            "ca_not_before_unix": now - 60,
            "leaf_not_before_unix": now - 30,
            "ca_not_after_unix": now + 604800,
            "leaf_not_after_unix": now + 259200,
        },
    }
    data = environment | {
        "env": env,
        "image": image,
        "evidence": canonical_json(previous).decode(),
        "preparation": preparation,
        "activation": digest("activation"),
        "activation_id": _uuid(),
        "profile": digest(profile),
        "manifest": profile["manifest_digest"],
        "now": now * 1000000,
        "instance": _uuid(),
        "operation": _uuid(),
        "request": _uuid(),
        "run": f"native-{uuid4().hex}",
    }
    async with ddl.connect() as conn:
        await conn.execute(
            text(f"CREATE TABLE {db.general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
        )
        data["installation"] = await bootstrap_schema(conn, general_database=db.general)
        await grant_schema_projection(conn)
        await install_rotation_routines(conn)
        for name in (_ALICE, _BOB):
            await conn.execute(text(f"GRANT {OPERATOR_ROLE} TO '{name}'@'%'"))
            await conn.execute(text(f"SET DEFAULT ROLE {OPERATOR_ROLE} FOR '{name}'@'%'"))
        await conn.execute(text(f"INSERT INTO {db.general}.palimpsest_hub_published_images VALUES (:image)"), data)
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_admin_receipts VALUES "
                "(:activation_id,:installation,NULL,'fixture','activate',:activation,'{}',1)"
            ),
            data,
        )
        await conn.execute(
            text("UPDATE palimpsest_native_state_schema SET custody_mode='sql_active', activation_receipt=:activation"),
            data,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_environments "
                "(environment_id,marker,deployment_id,project_id,user_id,worker_id,share_id,export_path,"
                "legacy_path_digest,preparation_generation,state) VALUES "
                "(:env,:marker,:deployment_id,:project_id,:user_id,:worker_id,:share_id,:export_path,"
                ":legacy_path_digest,'p1','ready')"
            ),
            data,
        )
        await conn.execute(
            text("INSERT INTO palimpsest_native_preparations VALUES (:env,'p1','c1',:preparation,NULL,:evidence,1)"),
            data,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_bindings VALUES (:env,'fixture',:profile,:manifest,:image,:activation,0)"
            ),
            data,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grants VALUES "
                "(:env,'original',:activation,'{}',:now+100000000,:now+200000000)"
            ),
            data,
        )
        await conn.execute(
            text("INSERT INTO palimpsest_native_grant_usage VALUES (:env,'original','eligible',0,'{}')"), data
        )
        await conn.commit()
    return SimpleNamespace(
        db=db,
        ddl=ddl,
        env=env,
        previous=previous,
        environment=environment,
        data=data,
        evidence=evidence,
        profile=profile | {"preparation_generation": "p2", "credentials_generation": "c2"},
        path=native_private_tmp_path,
        operator=db.engine(db.native, _ALICE),
    )


async def _rotate(fixture, *, actor=None, receipt=None, evidence=None, profile=None):
    evidence_path = fixture.path / "rotation.json"
    profile_path = fixture.path / "profile.json"
    token = _private(evidence_path, fixture.evidence if evidence is None else evidence)
    _private(profile_path, fixture.profile if profile is None else profile)
    engine = fixture.operator if actor is None else fixture.db.engine(fixture.db.native, actor)
    async with engine.begin() as conn:
        return await rotate_preparation(
            conn,
            rotation_path=evidence_path,
            expected_digest=token,
            receipt_id=receipt or _uuid(),
            new_profile_path=profile_path,
        )


async def _instance(conn, values, status):
    await conn.execute(
        text(
            "INSERT INTO palimpsest_native_instances "
            "(id,environment_id,preparation_generation,grant_id,run_id,project_id,created_by,request_id,"
            "request_digest,profile,profile_digest,image_id,manifest_digest,display_name,status,created_at,updated_at) "
            "VALUES (:instance,:env,'p1','original',:run,:project_id,:user_id,:request,:activation,'fixture',"
            ":profile,:image,:manifest,'fixture',:status,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
        ),
        values | {"status": status},
    )


async def _operation(conn, values, phase="settled", *, absence=False, status="error"):
    terminal = (
        canonical_json(
            {
                "schema": "palimpsest.native-terminal.v1",
                "environment": values["env"],
                "instance": values["instance"],
                "operation": values["operation"],
                "run": values["run"],
                "status": status,
                "server_id": None,
            }
        ).decode()
        if absence
        else None
    )
    await conn.execute(
        text(
            "INSERT INTO palimpsest_native_operations "
            "(id,environment_id,fence,instance_id,owner_nonce,project_id,user_id,controller_id,grant_id,"
            "action,intent_digest,phase,deadline_us,settlement_json,settlement_digest,receipt_digest) "
            "VALUES (:operation,:env,1,:instance,:request,:project_id,:user_id,'fixture','original','create',"
            ":activation,:phase,:now,:terminal,:terminal_digest,:terminal_digest)"
        ),
        values
        | {
            "phase": phase,
            "terminal": terminal,
            "terminal_digest": "sha256:" + hashlib.sha256(terminal.encode()).hexdigest() if terminal else None,
        },
    )


async def test_rotation_is_atomic_preserves_old_evidence_and_replays(rotation):
    fixture = rotation
    reader = fixture.db.engine(fixture.db.native, NATIVE_ADMIN)
    async with fixture.ddl.begin() as conn:
        await _instance(conn, fixture.data, "error")
        await _operation(conn, fixture.data, absence=True)
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='suspended'"))
        await conn.execute(text("UPDATE palimpsest_native_environments SET grant_id='original'"))
        await conn.execute(text("UPDATE palimpsest_native_environments SET state='disabled'"))
    before = await preparation_evidence(reader, fixture.env)
    assert before["drained"] and before["preparation"] == fixture.previous
    receipt_id = _uuid()
    receipt = await _rotate(fixture, receipt=receipt_id)
    assert await _rotate(fixture, receipt=receipt_id) == receipt
    with pytest.raises(NativeStateError, match="receipt conflict"):
        await _rotate(fixture, receipt=receipt_id, actor=_BOB)
    with pytest.raises(NativeStateError, match="receipt conflict"):
        await _rotate(fixture, receipt=receipt_id, evidence=fixture.evidence | {"installed_unix": fixture.data["now"]})
    result = await preparation_evidence(reader, fixture.env)
    expected = (
        fixture.previous
        | {key: fixture.evidence[key] for key in ("tls_validity", "worker_tls_fingerprints")}
        | {
            "rotated_from": fixture.data["preparation"],
        }
    )
    assert result["preparation"] == expected
    assert result["state"] == "disabled"
    assert result["preparation_digest"] == digest(
        {
            "environment": fixture.environment | {"preparation_generation": "p2"},
            "preparation": expected,
            "credential_generation": "c2",
        }
    )
    async with fixture.ddl.connect() as conn:
        assert (
            await conn.execute(
                text("SELECT grant_id,preparation_generation,revision FROM palimpsest_native_environments")
            )
        ).one() == (None, "p2", 1)
        assert (
            await conn.execute(
                text(
                    "SELECT profile_digest,manifest_digest,image_id,receipt_digest,revision "
                    "FROM palimpsest_native_bindings"
                )
            )
        ).one() == (
            digest(fixture.profile),
            fixture.data["manifest"],
            fixture.data["image"],
            receipt["receipt_digest"],
            1,
        )
        assert (
            await conn.execute(
                text("SELECT generation,predecessor_digest FROM palimpsest_native_preparations ORDER BY generation")
            )
        ).all() == [("p1", None), ("p2", fixture.data["preparation"])]
        assert (
            json.loads(
                await conn.scalar(
                    text("SELECT evidence_json FROM palimpsest_native_preparations WHERE generation='p1'")
                )
            )
            == fixture.previous
        )
        assert (
            await conn.execute(text("SELECT status,preparation_generation,historical FROM palimpsest_native_instances"))
        ).one() == ("error", "p1", 1)
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_operations")) == 1
    for actor in (NATIVE_ADMIN, NATIVE_API):
        async with fixture.db.engine(fixture.db.native, actor).begin() as conn:
            with pytest.raises(DBAPIError):
                await conn.execute(text("CALL palimpsest_native_rotate_preparation(NULL,NULL,NULL,NULL,NULL,NULL)"))


@pytest.mark.parametrize(
    ("blocked", "message"),
    (
        ("environment", "current drained environment"),
        ("pointer", "current drained environment"),
        ("operation", "operation is not settled"),
        ("effect", "effect is unresolved"),
        ("held", "instance still owns work"),
        ("retained", "instance still owns work"),
        ("creating", "instance still owns work"),
        ("resuming", "instance still owns work"),
        ("deleting", "instance still owns work"),
        ("error", "lacks provider-absence evidence"),
        ("deleted", "lacks provider-absence evidence"),
        ("selected", "selected grant is still open"),
        ("cleanup", "linked cleanup grant is still open"),
        ("resource", "provider resource absence is not proven"),
    ),
)
async def test_rotation_refuses_live_or_unproven_work(rotation, blocked, message):
    fixture = rotation
    async with fixture.ddl.begin() as conn:
        if blocked == "environment":
            await conn.execute(text("UPDATE palimpsest_native_environments SET state='held'"))
        elif blocked == "pointer":
            await conn.execute(text("UPDATE palimpsest_native_environments SET operation_id=:operation"), fixture.data)
        elif blocked == "selected":
            await conn.execute(text("UPDATE palimpsest_native_environments SET grant_id='original'"))
        elif blocked == "cleanup":
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_grants VALUES (:env,'cleanup',:activation,"
                    "JSON_OBJECT('cleanup_of_grant_id','original'),:now-1,:now+200000000)"
                ),
                fixture.data,
            )
            await conn.execute(
                text("INSERT INTO palimpsest_native_grant_usage VALUES (:env,'cleanup','eligible',0,'{}')"),
                fixture.data,
            )
        else:
            await _instance(
                conn, fixture.data, blocked if blocked not in {"operation", "effect", "resource"} else "error"
            )
            if blocked in {"operation", "effect"}:
                await _operation(conn, fixture.data, "held" if blocked == "operation" else "settled")
            if blocked == "effect":
                await conn.execute(
                    text(
                        "INSERT INTO palimpsest_native_effects VALUES "
                        "(:operation,1,:activation,:activation,'nova-create','uncertain',NULL,NULL,1)"
                    ),
                    fixture.data,
                )
            if blocked == "resource":
                await conn.execute(
                    text(
                        "INSERT INTO palimpsest_native_resources VALUES "
                        "(:env,'native_ports',:run,1,:run,:worker_id,'confirmed',:activation,NULL)"
                    ),
                    fixture.data,
                )
    before = await preparation_evidence(fixture.db.engine(fixture.db.native, NATIVE_ADMIN), fixture.env)
    assert not before["drained"]
    with pytest.raises(NativeGrantBindingError, match=message):
        await _rotate(fixture)
    async with fixture.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_preparations")) == 1
        assert await conn.scalar(text("SELECT revision FROM palimpsest_native_bindings")) == 0
        assert (
            await conn.scalar(
                text("SELECT COUNT(*) FROM palimpsest_native_admin_receipts WHERE action='rotate-preparation'")
            )
            == 0
        )


async def test_rotation_refuses_reviewed_identity_changes_and_invalid_pins(rotation):
    fixture = rotation
    for changes in (
        {"project_id": "9" * 32},
        {"user_id": "9" * 32},
        {"share_id": _uuid()},
        {"export": "192.0.2.1:6789:/volumes/other"},
        {"manifest_digest": None},
        {"publication_root": "/unreviewed"},
        {"enabled": False},
    ):
        with pytest.raises(NativeStateError, match="two generation fields"):
            await _rotate(fixture, profile=fixture.profile | changes)
    for changes in (
        {"worker_id": _uuid()},
        {"worker_port_id": _uuid()},
        {"worker_fixed_address": "192.0.2.77"},
        {"previous_preparation_digest": digest("wrong")},
    ):
        with pytest.raises(NativeStateError, match="worker or preparation identity differs"):
            await _rotate(fixture, evidence=fixture.evidence | changes)
    with pytest.raises(NativeStateError, match="new TLS pins"):
        await _rotate(
            fixture,
            evidence=fixture.evidence | {"worker_tls_fingerprints": fixture.previous["worker_tls_fingerprints"]},
        )
    with pytest.raises(NativeStateError, match="permitted window"):
        await _rotate(
            fixture,
            evidence=fixture.evidence
            | {
                "tls_validity": fixture.evidence["tls_validity"]
                | {
                    "leaf_not_after_unix": fixture.evidence["installed_unix"] + 172800,
                }
            },
        )
    assert await _rotate(fixture)


async def test_rotation_rollback_and_retry_with_expired_grants(rotation):
    fixture = rotation
    async with fixture.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_environments SET grant_id='original'"))
        await conn.execute(text("UPDATE palimpsest_native_grants SET expires_us=1"))
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grants VALUES (:env,'cleanup',:activation,"
                "JSON_OBJECT('cleanup_of_grant_id','original'),1,2)"
            ),
            fixture.data,
        )
        await conn.execute(
            text("INSERT INTO palimpsest_native_grant_usage VALUES (:env,'cleanup','eligible',0,'{}')"), fixture.data
        )
    evidence_path, profile_path = fixture.path / "rotation.json", fixture.path / "profile.json"
    expected = _private(evidence_path, fixture.evidence)
    _private(profile_path, fixture.profile)
    receipt_id = _uuid()
    async with fixture.operator.begin() as conn:
        receipt = await rotate_preparation(
            conn,
            rotation_path=evidence_path,
            expected_digest=expected,
            receipt_id=receipt_id,
            new_profile_path=profile_path,
        )
        await conn.rollback()
    reader = fixture.db.engine(fixture.db.native, NATIVE_ADMIN)
    assert (await preparation_evidence(reader, fixture.env))["generation"] == "p1"
    assert await _rotate(fixture, receipt=receipt_id) == receipt
    assert (await preparation_evidence(reader, fixture.env))["generation"] == "p2"


def _package_evidence(fixture, **changes):
    return (
        {
            key: fixture.evidence[key]
            for key in (
                "environment_id",
                "worker_id",
                "worker_port_id",
                "worker_fixed_address",
                "previous_preparation_digest",
                "previous_generation",
                "generation",
                "installed_unix",
            )
        }
        | {
            "schema": PACKAGE_ROTATION_SCHEMA,
            "credential_generation": "c1",
            "previous_package_sha256": "1" * 64,
            "package_sha256": "2" * 64,
            "worker_tls_fingerprints": fixture.previous["worker_tls_fingerprints"],
        }
        | changes
    )


async def test_package_rotation_replaces_only_package_pins_and_replays(rotation):
    fixture = rotation
    reader = fixture.db.engine(fixture.db.native, NATIVE_ADMIN)
    profile = fixture.profile | {"credentials_generation": "c1"}
    # A released held canary leaves a deleted current-generation row with an exact terminal settlement.
    async with fixture.ddl.begin() as conn:
        await _instance(conn, fixture.data, "deleted")
        await _operation(conn, fixture.data, absence=True, status="deleted")
    assert (await preparation_evidence(reader, fixture.env))["drained"]
    evidence = _package_evidence(fixture)
    receipt_id = _uuid()
    receipt = await _rotate(fixture, receipt=receipt_id, evidence=evidence, profile=profile)
    assert await _rotate(fixture, receipt=receipt_id, evidence=evidence, profile=profile) == receipt
    with pytest.raises(NativeStateError, match="receipt conflict"):
        await _rotate(fixture, receipt=receipt_id, evidence=evidence | {"installed_unix": 1}, profile=profile)
    expected = fixture.previous | {
        "package_sha256": "2" * 64,
        "source_package_sha256": "2" * 64,
        "rotated_from": fixture.data["preparation"],
    }
    result = await preparation_evidence(reader, fixture.env)
    assert (result["generation"], result["credential_generation"], result["preparation"]) == ("p2", "c1", expected)
    assert result["preparation_digest"] == digest(
        {
            "environment": fixture.environment | {"preparation_generation": "p2"},
            "preparation": expected,
            "credential_generation": "c1",
        }
    )
    async with fixture.ddl.connect() as conn:
        assert (
            await conn.execute(text("SELECT profile_digest,receipt_digest,revision FROM palimpsest_native_bindings"))
        ).one() == (digest(profile), receipt["receipt_digest"], 1)
        assert (
            await conn.execute(text("SELECT action,COUNT(*) FROM palimpsest_native_admin_receipts GROUP BY action"))
        ).all() == [("activate", 1), ("rotate-package", 1)]
    # A later credential rotation still needs a new credential generation and new TLS pins.
    tls = fixture.evidence | {
        "previous_generation": "p2",
        "generation": "p3",
        "previous_preparation_digest": result["preparation_digest"],
    }
    assert await _rotate(fixture, evidence=tls, profile=fixture.profile | {"preparation_generation": "p3"})


async def test_package_rotation_refuses_credential_tls_package_and_drain_changes(rotation):
    fixture = rotation
    profile = fixture.profile | {"credentials_generation": "c1"}
    for changes, message in (
        ({"worker_tls_fingerprints": fixture.evidence["worker_tls_fingerprints"]}, "recorded TLS pins"),
        ({"package_sha256": "1" * 64}, "recorded TLS pins and a new package"),
        ({"previous_package_sha256": "3" * 64}, "recorded TLS pins and a new package"),
        ({"installed_unix": fixture.data["now"]}, "recorded TLS pins and a new package"),
        ({"worker_port_id": _uuid()}, "worker or preparation identity differs"),
    ):
        with pytest.raises(NativeGrantBindingError, match=message):
            await _rotate(fixture, evidence=_package_evidence(fixture, **changes), profile=profile)
    with pytest.raises(NativeGrantBindingError, match="keeps the credential generation"):
        await _rotate(fixture, evidence=_package_evidence(fixture, credential_generation="c2"), profile=fixture.profile)
    for changes in (
        {"package_sha256": "2" * 63},
        {"package_sha256": "2" * 64 + "\n"},
        {"package_sha256": "C" * 64},
        {"package_sha256": 2},
    ):
        with pytest.raises(NativeStateError, match="invalid private native rotation"):
            await _rotate(fixture, evidence=_package_evidence(fixture, **changes), profile=profile)
    with pytest.raises(NativeStateError, match="invalid private native rotation"):
        await _rotate(fixture, evidence=_package_evidence(fixture, tls_validity={}), profile=profile)
    async with fixture.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_environments SET grant_id='original'"))
    with pytest.raises(NativeGrantBindingError, match="selected grant is still open"):
        await _rotate(fixture, evidence=_package_evidence(fixture), profile=profile)
    async with fixture.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_preparations")) == 1
        assert await conn.scalar(text("SELECT revision FROM palimpsest_native_bindings")) == 0


async def test_rotation_routine_upgrade_requires_active_bound_ledger(rotation):
    fixture = rotation
    async with fixture.ddl.connect() as conn:
        await conn.execute(text("DROP PROCEDURE palimpsest_native_rotate_package"))
        assert (await upgrade_rotation_routines(conn))["routines"][-1] == "palimpsest_native_rotate_package"
        await conn.execute(text("UPDATE palimpsest_native_state_schema SET custody_mode='offline'"))
        await conn.commit()
        with pytest.raises(NativeStateError, match="active native SQL ledger"):
            await upgrade_rotation_routines(conn)
        await conn.execute(text("UPDATE palimpsest_native_state_schema SET custody_mode='sql_active'"))
        await conn.commit()
    profile = fixture.profile | {"credentials_generation": "c1"}
    assert await _rotate(fixture, evidence=_package_evidence(fixture), profile=profile)
