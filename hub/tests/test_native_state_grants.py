"""Disposable MariaDB tests for immutable cleanup and exact recovery approvals."""

from __future__ import annotations

import json
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from palimpsest_hub.native_state_schema import bootstrap_schema
from palimpsest_hub.services.native_state_connection import NativeStateError
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_grants import SQL_GRANT_SCHEMA, grant_command, install_grant_routine
from palimpsest_hub.services.native_state_recovery import (
    RECOVERY_VERSION,
    legacy_absence,
    legacy_recovery_projection,
    recovery_digests,
)


@pytest.fixture
async def grants(native_mariadb):
    db = native_mariadb
    ddl = db.engine(db.native)
    project, actor, marker = (uuid4().hex for _ in range(3))
    environment, deployment, worker, share, image = (str(uuid4()) for _ in range(5))
    preparation = {"source_package_sha256": "a" * 64, "probe_source_sha256": "b" * 64}
    pins = digest(preparation)
    now = int(time.time())
    tls = {
        "ca_not_before_unix": now - 60,
        "leaf_not_before_unix": now - 60,
        "ca_not_after_unix": now + 500000,
        "leaf_not_after_unix": now + 400000,
    }
    approval = {
        **preparation,
        "schema": SQL_GRANT_SCHEMA,
        "environment": environment,
        "grant_id": "original",
        "project_id": project,
        "user_id": actor,
        "preparation_generation": "gen-1",
        "expires_unix": now + 600,
        "cleanup_expires_unix": now + 900,
        "actions": ["run", "cleanup"],
        "limits": dict.fromkeys(("access_rules", "cpu_servers", "gpu_servers", "images", "ports", "volumes"), 8),
        "max_seconds": 300,
        "boot_gib": 12,
        "max_gpu_seconds": 3600,
        "flavors": {"cpu": str(uuid4()), "gpu": None},
        "source_digest": digest("manifest"),
        "allow_retained": True,
        "allow_path_scoped_ceph": True,
        "cleanup_reserve_seconds": 60,
    }
    async with ddl.connect() as conn:
        await conn.execute(
            text(f"CREATE TABLE {db.general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
        )
        await bootstrap_schema(conn, general_database=db.general)
        installation = await conn.scalar(text("SELECT installation_id FROM palimpsest_native_state_schema"))
        await install_grant_routine(conn)
        await conn.execute(
            text(f"INSERT INTO {db.general}.palimpsest_hub_published_images VALUES (:id)"), {"id": image}
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_environments (environment_id,marker,deployment_id,project_id,user_id,worker_id,"
                "share_id,export_path,preparation_generation,state) "
                "VALUES (:environment,:marker,:deployment,:project,:actor,:worker,:share,'/fixture','gen-1','ready')"
            ),
            {
                "environment": environment,
                "marker": marker,
                "deployment": deployment,
                "project": project,
                "actor": actor,
                "worker": worker,
                "share": share,
            },
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_preparations "
                "(environment_id,generation,credential_generation,preparation_digest,evidence_json,created_us) "
                "VALUES (:environment,'gen-1','cred-1',:pins,:evidence,17)"
            ),
            {"environment": environment, "pins": pins, "evidence": json.dumps(preparation | {"tls_validity": tls})},
        )
        await conn.commit()
    operator = db.engine(db.native, "palimpsest_native_admin")

    async def command(action, document=None, *, grant_id=None):
        return await grant_command(
            operator, action, environment, grant_id or document["grant_id"], str(uuid4()), document
        )

    await command("register", approval)
    await command("select", grant_id="original")
    return SimpleNamespace(
        db=db,
        ddl=ddl,
        operator=operator,
        command=command,
        approval=approval,
        environment=environment,
        image=image,
        project=project,
        actor=actor,
        now=now,
        installation=installation,
        deployment=deployment,
        worker=worker,
        share=share,
        pins=pins,
    )


async def test_mariadb_linked_cleanup_grant_is_immutable_and_never_default(grants):
    g = grants
    linked = g.approval | {
        "grant_id": "cleanup-a",
        "cleanup_of_grant_id": "original",
        "actions": ["cleanup"],
        "expires_unix": g.now - 60,
        "cleanup_expires_unix": g.now + 600,
        "limits": dict.fromkeys(g.approval["limits"], 0),
        "max_gpu_seconds": 0,
        "allow_retained": False,
        "cleanup_reserve_seconds": 0,
    }
    async with g.ddl.begin() as conn:
        await conn.execute(
            text(
                "UPDATE palimpsest_native_preparations SET evidence_json=JSON_SET(evidence_json,"
                "'$.tls_validity.leaf_not_after_unix',UNIX_TIMESTAMP()-1)"
            )
        )
        await conn.execute(text("UPDATE palimpsest_native_environments SET state='held'"))
    await g.command("revoke", grant_id="original")
    receipt = await g.command("register", linked)
    assert await g.command("register", linked) == receipt
    for changes in (
        {"source_digest": digest("wrong image")},
        {"limits": linked["limits"] | {"ports": 1}},
        {"actions": ["run", "cleanup"]},
        {"cleanup_of_grant_id": "cleanup-a"},
        {"cleanup_of_grant_id": "wrong"},
        {"preparation_generation": "another"},
        {"cleanup_expires_unix": g.now + 3601},
        {"allow_retained": True},
        {"recovery": {}},
    ):
        with pytest.raises(NativeStateError):
            await g.command("register", linked | {"grant_id": "cleanup-b"} | changes)
    with pytest.raises(NativeStateError):
        await g.command("register", linked | {"max_seconds": 61})
    async with g.ddl.begin() as conn:
        assert (await conn.execute(text("SELECT state,grant_id FROM palimpsest_native_environments"))).one() == (
            "held",
            "original",
        )
        await conn.execute(text("UPDATE palimpsest_native_environments SET state='ready'"))
    with pytest.raises(NativeStateError):
        await g.command("select", grant_id="cleanup-a")


@pytest.mark.parametrize(
    ("limit", "message"),
    [
        ("leaf", "native grant outlives worker leaf certificate"),
        ("ca", "native grant outlives worker CA certificate"),
        ("floor", "native grant outlives worker leaf certificate"),
        ("missing", "native preparation lacks certificate validity evidence"),
    ],
)
async def test_run_grant_register_and_select_enforce_bound_certificate_validity(grants, limit, message):
    g = grants
    waiting = g.approval | {"grant_id": "waiting"}
    await g.command("register", waiting)
    async with g.ddl.begin() as conn:
        if limit == "missing":
            await conn.execute(
                text(
                    "UPDATE palimpsest_native_preparations SET evidence_json=JSON_REMOVE(evidence_json,'$.tls_validity')"
                )
            )
        else:
            certificate = "ca" if limit == "ca" else "leaf"
            deadline = waiting["expires_unix"] + 172800 if limit == "floor" else waiting["cleanup_expires_unix"]
            await conn.execute(
                text("UPDATE palimpsest_native_preparations SET evidence_json=JSON_SET(evidence_json,:path,:deadline)"),
                {"path": f"$.tls_validity.{certificate}_not_after_unix", "deadline": deadline},
            )
        before = (
            await conn.execute(
                text("SELECT grant_id,revision,usage_json FROM palimpsest_native_grant_usage ORDER BY grant_id")
            )
        ).all()
    for action, document, grant_id in (
        ("register", waiting | {"grant_id": "new"}, None),
        ("register", waiting, None),
        ("select", None, "waiting"),
    ):
        with pytest.raises(NativeStateError, match=message):
            await g.command(action, document, grant_id=grant_id)
    async with g.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT grant_id FROM palimpsest_native_environments")) == "original"
        assert (
            await conn.execute(
                text("SELECT grant_id,revision,usage_json FROM palimpsest_native_grant_usage ORDER BY grant_id")
            )
        ).all() == before


async def test_manifest_binding_refuses_project_source_register_and_select(grants):
    g = grants
    approval = g.approval | {
        "grant_id": "project-grant",
        "source_project_id": g.project,
        "source_digest": None,
        "max_gpu_seconds": 0,
        "limits": g.approval["limits"] | {"gpu_servers": 0},
    }
    await g.command("register", approval)
    async with g.ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_bindings "
                "(environment_id,profile_alias,profile_digest,manifest_digest,receipt_digest) "
                "VALUES (:env,'fixture',:profile,:manifest,:receipt)"
            ),
            {
                "env": g.environment,
                "profile": digest("profile"),
                "manifest": g.approval["source_digest"],
                "receipt": digest("receipt"),
            },
        )
        before = (
            await conn.execute(
                text("SELECT grant_id,revision,usage_json FROM palimpsest_native_grant_usage ORDER BY grant_id")
            )
        ).all()
    message = "native manifest binding refuses source_project_id grants"
    with pytest.raises(NativeStateError, match=message):
        await g.command("register", approval | {"grant_id": "new-project-grant"})
    with pytest.raises(NativeStateError, match=message):
        await g.command("select", grant_id="project-grant")
    async with g.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT grant_id FROM palimpsest_native_environments")) == "original"
        assert (
            await conn.execute(
                text("SELECT grant_id,revision,usage_json FROM palimpsest_native_grant_usage ORDER BY grant_id")
            )
        ).all() == before


async def test_mariadb_recovery_exact_bytes_and_monotonic_usage(grants):
    g = grants
    event_id = str(uuid4())
    run = "native-" + uuid4().hex
    seed = {
        "native": {"runs": {run: {"status": "cleaned", "outcome": "failure", "grant_id": "historical"}}},
        "history": [{"role": run, "kind": "native_ports", "resource": {"id": event_id}, "absent_at": 22.000004}],
    }
    imported = legacy_recovery_projection(seed)
    evidence = canonical_json({"sql_recovery": imported}).decode()
    async with g.ddl.begin() as conn:
        values = {"env": g.environment, "installation": g.installation, "evidence": evidence}
        for action in ("reserve-handoff", "complete-handoff"):
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_admin_receipts "
                    "(receipt_id,installation_id,environment_id,actor,action,receipt_digest,evidence_json,created_us) "
                    "VALUES (:id,:installation,:env,'offline',:action,:digest,:evidence,1)"
                ),
                values | {"id": str(uuid4()), "action": action, "digest": digest(action)},
            )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grants "
                "(environment_id,grant_id,digest,approval_json,expires_us,cleanup_expires_us) "
                "VALUES (:env,'historical',:digest,'{}',1,2)"
            ),
            values | {"digest": digest("historical")},
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grant_usage (environment_id,grant_id,state,usage_json) "
                "VALUES (:env,'historical','historical',JSON_OBJECT('cpu_servers',2,'ports',2))"
            ),
            values,
        )
    proof = await recovery_digests(g.operator, g.environment)
    recovery = {key: proof[key] for key in ("version", "preparation_sha256", "history_sha256", "runs")}
    assert recovery == {
        "version": RECOVERY_VERSION,
        "preparation_sha256": digest(
            [
                RECOVERY_VERSION,
                "preparation",
                g.environment,
                "gen-1",
                g.deployment,
                g.project,
                g.actor,
                g.worker,
                g.share,
                "cred-1",
                g.pins,
                None,
                17,
            ]
        ),
        "history_sha256": digest([RECOVERY_VERSION, "history", json.loads(imported["history_json"])]),
        "runs": imported["runs"],
    }
    api = g.db.engine(g.db.native, "palimpsest_native_api")
    async with api.connect() as conn:
        assert await legacy_absence(conn, g.environment) == [
            {
                "run_id": run,
                "kind": "native_ports",
                "provider_id": event_id,
                "evidence": {"id": event_id},
            }
        ]
        with pytest.raises(DBAPIError):
            await conn.execute(
                text("CALL palimpsest_native_recovery_snapshot(:env,'gen-1',@proof)"), {"env": g.environment}
            )
    proposed = g.approval | {"grant_id": "recover-a"}
    for wrong in (
        {},
        {"recovery": recovery | {"history_sha256": digest("stale")}},
        {"recovery": recovery | {"runs": {}}},
        {"recovery": recovery | {"version": "legacy"}},
    ):
        with pytest.raises(NativeStateError):
            await g.command("register", proposed | wrong)
    receipt = await g.command("register", proposed | {"recovery": recovery})
    async with g.ddl.begin() as conn:
        assert (
            json.loads(
                await conn.scalar(
                    text("SELECT usage_json FROM palimpsest_native_grant_usage WHERE grant_id='recover-a'")
                )
            )["ports"]
            == 2
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_instances "
                "(id,environment_id,preparation_generation,grant_id,run_id,project_id,created_by,request_id,request_digest,"
                "profile,profile_digest,image_id,manifest_digest,display_name,status,created_at,updated_at) "
                "VALUES (:id,:env,'gen-1','original',:run,:project,:actor,:request,:digest,'test',:digest,:image,:digest,"
                "'test','deleted',UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
            ),
            {
                "id": str(uuid4()),
                "env": g.environment,
                "run": "native-" + uuid4().hex,
                "project": g.project,
                "actor": g.actor,
                "digest": digest("request"),
                "image": g.image,
                "request": str(uuid4()),
            },
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grant_debits (environment_id,grant_id,run_id,charge_json,debit_digest,created_us) "
                "SELECT environment_id,grant_id,run_id,JSON_OBJECT('ports',1,'cpu_servers',1),:digest,2 "
                "FROM palimpsest_native_instances"
            ),
            {"digest": digest("charge")},
        )
    await g.command("select", grant_id="recover-a")
    async with g.ddl.begin() as conn:
        usage = json.loads(
            await conn.scalar(text("SELECT usage_json FROM palimpsest_native_grant_usage WHERE grant_id='recover-a'"))
        )
        assert usage["ports"] == usage["cpu_servers"] == 3
        await conn.execute(
            text("UPDATE palimpsest_native_preparations SET predecessor_digest=:changed"),
            {"changed": digest("different preparation history")},
        )
    with pytest.raises(NativeStateError):
        await g.command("select", grant_id="recover-a")
    assert await g.command("register", proposed | {"recovery": recovery}) == receipt


async def test_mariadb_recovery_hashes_only_terminal_failed_runs(grants):
    g = grants
    run = "native-" + uuid4().hex
    instance, operation, provider, owner, request = (str(uuid4()) for _ in range(5))
    values = {
        "env": g.environment,
        "run": run,
        "instance": instance,
        "operation": operation,
        "provider": provider,
        "owner": owner,
        "request": request,
        "project": g.project,
        "actor": g.actor,
        "image": g.image,
        "intent": digest("intent"),
        "binding": digest("port ownership"),
        "absence": digest("port readback"),
    }
    async with g.ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_instances "
                "(id,environment_id,preparation_generation,grant_id,run_id,project_id,created_by,request_id,request_digest,"
                "profile,profile_digest,image_id,manifest_digest,display_name,status,server_id,created_at,updated_at) "
                "VALUES (:instance,:env,'gen-1','original',:run,:project,:actor,:request,:intent,'test',:intent,:image,"
                ":intent,'test','retained',:provider,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
            ),
            values,
        )
        retained = {"error_code": "native_resume_failed", "status": "retained"}
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_operations "
                "(id,environment_id,fence,instance_id,owner_nonce,project_id,user_id,controller_id,grant_id,action,"
                "intent_digest,phase,deadline_us,settlement_json,settlement_digest,receipt_digest) "
                "VALUES (:operation,:env,1,:instance,:owner,:project,:actor,'controller','original','resume',:intent,"
                "'settled',1,:settlement,:receipt,:receipt)"
            ),
            values | {"settlement": canonical_json(retained).decode(), "receipt": digest(retained)},
        )
    assert (await recovery_digests(g.operator, g.environment))["runs"] == {}
    error = {"error_code": "native_allocation_failed", "status": "error"}
    values |= {"settlement": canonical_json(error).decode(), "receipt": digest(error)}
    async with g.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET status='error',server_id=NULL"))
        await conn.execute(
            text(
                "UPDATE palimpsest_native_operations SET action='create',settlement_json=:settlement,"
                "settlement_digest=:receipt,receipt_digest=:receipt"
            ),
            values,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_resources "
                "(environment_id,kind,role,incarnation,run_id,provider_id,state,binding_digest) "
                "VALUES (:env,'native_ports',:run,1,:run,:provider,'absent',:binding)"
            ),
            values,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_effects "
                "(operation_id,effect_seq,one_shot_key,binding_digest,action,state,provider_id,receipt_digest,created_us) "
                "VALUES (:operation,1,:intent,:binding,'port-delete','absent',:provider,:absence,24)"
            ),
            values,
        )
    proof = await recovery_digests(g.operator, g.environment)
    assert proof["runs"] == {
        run: digest(
            [
                RECOVERY_VERSION,
                "run",
                run,
                instance,
                [
                    [1, operation, "create", "original", values["intent"], values["receipt"], values["receipt"], None],
                ],
            ]
        )
    }
    assert proof["history_sha256"] == digest(
        [
            RECOVERY_VERSION,
            "history",
            [
                ["effect", 1, 1, run, run, "port-delete", provider, values["binding"], values["absence"], 24],
                ["resource", 1, 1, run, run, "native_ports", provider, values["binding"], values["receipt"]],
            ],
        ]
    )
