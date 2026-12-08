"""Independent MariaDB clients contest native admission. Galera faults are synthetic."""

# Fixture imports are deliberately visible to pytest's fixture discovery.
# ruff: noqa: F811
from __future__ import annotations

import asyncio
import json
import multiprocessing
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks, HTTPException
from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_instances import (  # noqa: F401 - pytest discovers imported fixtures
    NATIVE_PATH,
    PROJECT,
    USER,
    instance_hub,
    native_hub,
    native_mutation_hub,
    native_routes,
)
from test_native_state_cleanup import _authorization, _claim, _held

from palimpsest_hub.api import hub as hub_api
from palimpsest_hub.api.native_instances import NativeInstanceRequest
from palimpsest_hub.services import native_state_runtime as runtime
from palimpsest_hub.services import published_images
from palimpsest_hub.services.native_state_admission import admit
from palimpsest_hub.services.native_state_cleanup import authorize_cleanup
from palimpsest_hub.services.native_state_connection import NativeStateError, UnknownNativeCommit
from palimpsest_hub.services.native_state_effects import ExecutorFence, transition
from palimpsest_hub.services.native_state_evidence import ReceiptSpool, canonical_json, digest


async def _plan(fixture, body):
    runtime = fixture.runtime
    actor = {"project_id": PROJECT, "user_id": USER, "token": "fixture-original-human-token"}
    request = NativeInstanceRequest.model_validate(body).request_body()
    async with fixture.api.connect() as conn:
        replay, plan = await runtime._plan(conn, fixture.h.settings, actor, "create", None, request)
    assert replay is None
    await runtime._prepare(actor, plan)
    return {
        key: value
        for key, value in plan.items()
        if key
        not in {
            "settings",
            "snapshot",
            "native_snapshot",
            "profile_data",
            "request_data",
        }
    }


def _attempt(url, plan, arrived, ready, result):
    async def execute():
        errors = []
        engine = create_async_engine(url, hide_parameters=True, connect_args={"connect_timeout": 5})
        event.listen(engine.sync_engine, "handle_error", lambda context: errors.append(str(context.original_exception)))
        try:
            async with engine.connect() as conn:
                connection_id = await conn.scalar(text("SELECT CONNECTION_ID()"))
            arrived.put(connection_id)
            if not ready.wait(8):
                raise TimeoutError("native admission race did not start")
            decision = await admit(engine, plan)
            result.put((decision.verdict, decision.instance_id, decision.fence))
        except NativeStateError:
            result.put(("db_error", errors, None))
        finally:
            await engine.dispose()

    asyncio.run(execute())


async def _race(url, *plans):
    context = multiprocessing.get_context("spawn")
    arrived, result, ready = context.Queue(), context.Queue(), context.Event()
    children = [context.Process(target=_attempt, args=(url, plan, arrived, ready, result)) for plan in plans]
    try:
        for child in children:
            child.start()
        connections = [await asyncio.to_thread(arrived.get, True, 12) for _ in plans]
        ready.set()
        outcomes = [await asyncio.to_thread(result.get, True, 10) for _ in plans]
        assert all(outcome[0] != "db_error" for outcome in outcomes), outcomes
        for child in children:
            await asyncio.to_thread(child.join, 2)
            assert child.exitcode == 0
        return connections, outcomes
    finally:
        ready.set()
        for child in children:
            if child.is_alive():
                child.terminate()
                await asyncio.to_thread(child.join, 2)
        arrived.close()
        result.close()


async def test_last_unit_three_independent_processes_and_no_stale_dispatch(native_mutation_hub):
    n = native_mutation_hub
    first, second = [await _plan(n, n.body | {"request_id": str(uuid4())}) for _ in range(2)]
    connections, choices = await _race(n.api.url, first, second)
    assert sorted(result[0] for result in choices) == ["accepted", "conflict"]
    _, winner_id, accepted_fence = next(result for result in choices if result[0] == "accepted")
    winner = next(plan for plan in (first, second) if plan["instance"] == winner_id)
    replay_connections, replay = await _race(n.api.url, winner | {"owner": str(uuid4()), "operation": str(uuid4())})
    assert len(set(connections + replay_connections)) == 3
    assert replay == [("replay", winner_id, None)]
    assert (await admit(n.api, winner | {"fingerprint": digest("changed body")})).verdict == "conflict"
    assert (await n.h.client.delete(f"{NATIVE_PATH}/{winner_id}")).status_code == 409
    fence = ExecutorFence(
        winner["environment"],
        winner["operation"],
        accepted_fence,
        winner["owner"],
        winner["controller"],
        winner["actor"],
        winner["project"],
    )
    await transition(n.api, fence, "claim")
    proof = digest("stale attempt")
    with pytest.raises(NativeStateError):
        await transition(
            n.api, replace(fence, owner=str(uuid4())), "arm", sequence=1, action="port-create", key=proof, binding=proof
        )
    async with n.admin.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_grant_debits")) == 1
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_effects")) == 0
        assert (
            await conn.scalar(
                text(
                    "SELECT CAST(JSON_VALUE(usage_json,'$.cpu_servers') AS UNSIGNED) FROM palimpsest_native_grant_usage"
                )
            )
            == 1
        )
    async with n.general.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_runtime_blob_references")) == 1


class _FaultEngine:
    def __init__(self, engine, *, committed):
        self.engine, self.committed, self.commits = engine, committed, 0

    @asynccontextmanager
    async def connect(self):
        async with self.engine.connect() as connection:
            fault = self

            class Connection:
                def __getattr__(self, key):
                    return getattr(connection, key)

                async def commit(self):
                    fault.commits += 1
                    if fault.commits == 1 and not fault.committed:
                        await connection.rollback()
                        raise OperationalError(None, None, Exception(1213, "synthetic certification rollback"))
                    await connection.commit()
                    if fault.commits == 1:
                        raise OSError("synthetic loss of the writer acknowledgement")

            yield Connection()


@pytest.mark.parametrize("committed", [False, True])
async def test_synthetic_writer_fault_known_abort_retries_unknown_commit_never_claims(native_mutation_hub, committed):
    n = native_mutation_hub
    plan = await _plan(n, n.body)
    fault = _FaultEngine(n.api, committed=committed)
    if committed:
        with pytest.raises(UnknownNativeCommit):
            await admit(fault, plan)
        assert fault.commits == 1
        replay = await admit(n.api, plan)
        assert replay.verdict == "replay" and replay.instance_id == plan["instance"]
    else:
        assert (await admit(fault, plan)).verdict == "accepted"
        assert fault.commits == 2
    async with n.admin.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_grant_debits")) == 1
        assert await conn.scalar(text("SELECT phase FROM palimpsest_native_operations")) == "accepted"
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_effects")) == 0


async def test_split_definer_binding_change_rolls_back_both_schemas_and_api_cannot_call_inner(native_mutation_hub):
    n = native_mutation_hub
    plan = await _plan(n, n.body)
    async with n.general.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_hub_published_images SET storage_binding_json='{}' WHERE id=:image"), plan
        )
    with pytest.raises(NativeStateError):
        await admit(n.api, plan)
    async with n.admin.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_grant_debits")) == 0
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_instances")) == 0
        assert await conn.scalar(text("SELECT state FROM palimpsest_native_environments")) == "ready"
        for name in ("palimpsest_native_definer", "palimpsest_native_inner_definer"):
            schema = n.db.native if name == "palimpsest_native_definer" else n.db.general
            grants = (await conn.execute(text(f"SHOW GRANTS FOR '{name}'@'%'"))).scalars().all()
            assert not any(f"`{schema}`." in grant and "PROCEDURE" not in grant for grant in grants)
    async with n.general.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_runtime_blob_references")) == 0
    async with n.api.connect() as conn:
        with pytest.raises(OperationalError) as error:
            await conn.execute(text("CALL palimpsest_native_admit_inner()"))
        assert error.value.orig.args[0] == 1370


async def test_sql_create_uses_current_binding_digest_and_manifest(native_mutation_hub):
    n = native_mutation_hub
    plan = await _plan(n, n.body)
    profile = digest("new-profile")
    async with n.admin.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_native_bindings SET profile_digest=:profile,manifest_digest=:manifest"),
            {"profile": profile, "manifest": digest("another-manifest")},
        )
    assert (await admit(n.api, plan)).verdict == "conflict"
    updated = plan | {"profile_digest": profile}
    assert (await admit(n.api, updated)).verdict == "conflict"
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_bindings SET manifest_digest=:manifest"), plan)
        raw = await conn.scalar(text("SELECT approval_json FROM palimpsest_native_grants WHERE grant_id='fixture'"))
        approval = json.loads(raw)
        project_approval = approval | {"source_digest": None, "source_project_id": plan["project"]}
        await conn.execute(
            text("UPDATE palimpsest_native_grants SET approval_json=:approval,digest=:digest WHERE grant_id='fixture'"),
            {"approval": canonical_json(project_approval).decode(), "digest": digest(project_approval)},
        )
    assert (await admit(n.api, updated | {"grant_digest": digest(project_approval)})).verdict == "conflict"
    async with n.admin.begin() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_grant_debits")) == 0
        await conn.execute(
            text("UPDATE palimpsest_native_grants SET approval_json=:approval,digest=:digest WHERE grant_id='fixture'"),
            {"approval": raw, "digest": plan["grant_digest"]},
        )
    assert (await admit(n.api, updated)).verdict == "accepted"


async def test_publication_audits_commit_with_the_only_native_intent(native_mutation_hub):
    n = native_mutation_hub
    plan = await _plan(n, n.body)
    migration, composition, ack = (digest(key) for key in ("migration", "composition", "ack"))
    migration_seal = json.dumps({"digest": migration})
    composition_seal = json.dumps({"assessment": {"report_digest": composition, "acknowledgement_digest": ack}})
    async with n.general.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_hub_migration_records (image_id,manifest_digest,check_id,request_fingerprint,seal,slots) "
                "VALUES (:image,:manifest,:operation,:fingerprint,:seal,'[]')"
            ),
            plan | {"seal": migration_seal},
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_hub_composition_records (image_id,manifest_digest,seal) "
                "VALUES (:image,:manifest,:seal)"
            ),
            plan | {"seal": composition_seal},
        )
    plan.update(
        migration_sha=digest_raw(migration_seal),
        migration_report=migration,
        migration_reason="launch-allowed",
        composition_sha=digest_raw(composition_seal),
        composition_report=composition,
        ack=ack,
    )
    with pytest.raises(NativeStateError):
        await admit(n.api, plan | {"ack": digest("wrong ack")})
    async with n.general.connect() as conn:
        for table in ("runtime_blob_references", "hub_migration_audit", "hub_composition_audit"):
            assert await conn.scalar(text(f"SELECT COUNT(*) FROM palimpsest_{table}")) == 0
    assert (await admit(n.api, plan)).verdict == "accepted"
    assert (await admit(n.api, plan)).verdict == "replay"
    async with n.general.connect() as conn:
        for kind, report in (("migration", migration), ("composition", composition)):
            row = (
                await conn.execute(
                    text(f"SELECT operation_id,instance_id,report_digest,action FROM palimpsest_hub_{kind}_audit")
                )
            ).one()
            assert row == (plan["request"], plan["instance"], report, "start")


def digest_raw(document):
    import hashlib

    return hashlib.sha256(document.encode()).hexdigest()


async def test_general_schema_contract_drift_rolls_back_admission(native_mutation_hub):
    n = native_mutation_hub
    plan = await _plan(n, n.body)
    async with n.general.begin() as conn:
        await conn.execute(text("ALTER TABLE palimpsest_hub_migration_audit MODIFY reason VARCHAR(41) NOT NULL"))
    with pytest.raises(NativeStateError):
        await admit(n.api, plan)
    async with n.admin.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_instances")) == 0


async def test_response_receipt_survives_failed_sql_checkpoint(
    native_mutation_hub, native_private_tmp_path, monkeypatch
):
    n = native_mutation_hub
    plan = await _plan(n, n.body)
    decision = await admit(n.api, plan)
    fence = ExecutorFence(
        plan["environment"],
        plan["operation"],
        decision.fence,
        plan["owner"],
        plan["controller"],
        plan["actor"],
        plan["project"],
    )
    await transition(n.api, fence, "claim")
    real_transition = n.runtime.transition

    async def lose_checkpoint(engine, identity, step, **kwargs):
        if step == "checkpoint":
            raise NativeStateError("test: SQL became unavailable after the response")
        return await real_transition(engine, identity, step, **kwargs)

    monkeypatch.setattr(n.runtime, "transition", lose_checkpoint)
    env = object.__new__(n.runtime._SQLCloudEnv)
    directory = native_private_tmp_path / "receipt-spool"
    directory.mkdir(mode=0o700)
    # Filesystem identity is synthetic; the real spool publishes and syncs bytes.
    spool = ReceiptSpool(directory, SimpleNamespace(verify=lambda *args: None))
    env.plan, env.prepared, env.engine, env.fence = plan, {"spool": spool}, n.api, fence
    env.loop, env.effect_sequence, env.blocked = asyncio.get_running_loop(), 0, False
    env._native_authorize = lambda: None
    resource_id, request_id = str(uuid4()), "req-" + str(uuid4())
    calls = []

    def provider():
        calls.append("called")
        return SimpleNamespace(id=resource_id, request_id=request_id)

    with pytest.raises(NativeStateError, match="became unavailable"):
        await asyncio.to_thread(env.native_effect, "port-create", {}, provider)
    assert env.blocked and calls == ["called"]
    with pytest.raises(n.runtime.CloudEnvError, match="HOLD"):
        await asyncio.to_thread(env.native_effect, "port-create", {}, provider)
    assert calls == ["called"]
    (receipt,) = directory.iterdir()
    value = json.loads(receipt.read_bytes())
    assert (value["resource_id"], value["provider_request_id"]) == (resource_id, request_id)
    assert receipt.stat().st_mode & 0o777 == 0o600
    async with n.admin.connect() as conn:
        assert (await conn.execute(text("SELECT state,provider_id FROM palimpsest_native_effects"))).one() == (
            "armed",
            None,
        )


async def test_delete_uses_one_linked_cleanup_grant_after_original_expires(native_mutation_hub):
    n = native_mutation_hub
    response = await n.h.client.post(NATIVE_PATH, json=n.body)
    assert response.status_code == 202, response.text
    identity = response.json()["id"]
    path = f"{NATIVE_PATH}/{identity}"
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grants SET expires_us=1, cleanup_expires_us=2"))
        for grant in ("cleanup-a", "cleanup-b"):
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_grants (environment_id,grant_id,digest,approval_json,expires_us,cleanup_expires_us) "
                    "VALUES (:env,:grant,:digest,JSON_OBJECT('preparation_generation','prep','actions',JSON_ARRAY('cleanup'),"
                    "'cleanup_of_grant_id','fixture'),1,(UNIX_TIMESTAMP()+120)*1000000)"
                ),
                {"env": n.environment, "grant": grant, "digest": digest(grant)},
            )
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_grant_usage (environment_id,grant_id,state,usage_json) "
                    "VALUES (:env,:grant,'eligible','{}')"
                ),
                {"env": n.environment, "grant": grant},
            )
    assert (await n.h.client.delete(path)).status_code == 409
    async with n.admin.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_native_grant_usage SET state='suspended' WHERE grant_id='cleanup-b'")
        )
    deleted = await n.h.client.delete(path)
    assert deleted.status_code == 202, deleted.text
    assert (await n.h.client.get(path)).json()["status"] == "deleted"
    async with n.admin.connect() as conn:
        operation_grant = await conn.scalar(
            text("SELECT grant_id FROM palimpsest_native_operations WHERE action='delete'")
        )
        assert operation_grant == "cleanup-a"
        assert await conn.scalar(text("SELECT grant_id FROM palimpsest_native_instances")) == "fixture"
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_grant_debits")) == 1


@pytest.fixture
def postcommit_fault(monkeypatch):
    listeners = []

    def inject(engine, routine):
        accept, run = getattr(runtime, routine), runtime._run
        outages = []

        def reject(*args):
            if outages and outages[-1]:
                raise NativeStateError("synthetic outage after admission commit")

        async def lose_sql(*args, **kwargs):
            decision = await accept(*args, **kwargs)
            if decision.verdict == "accepted":
                outages.append(True)
            return decision

        async def dispatch(*args):
            assert outages[-1]
            outages[-1] = False
            await run(*args)

        event.listen(engine.sync_engine, "before_cursor_execute", reject)
        listeners.append((engine.sync_engine, reject))
        monkeypatch.setattr(runtime, routine, lose_sql)
        monkeypatch.setattr(runtime, "_run", dispatch)
        return outages

    yield inject
    for engine, listener in listeners:
        event.remove(engine, "before_cursor_execute", listener)


@pytest.mark.parametrize("report_readable", [True, False])
async def test_native_mutations_dispatch_during_postcommit_response_outage(
    native_mutation_hub, postcommit_fault, monkeypatch, report_readable
):
    n = native_mutation_hub
    outages = postcommit_fault(n.api, "admit")
    client = n.h.client

    created = await client.post(NATIVE_PATH, json=n.body)
    assert created.status_code == 202, created.text
    initial = created.json()
    path = f"{NATIVE_PATH}/{initial['id']}"
    assert initial["status"] == "creating"
    assert initial["request_id"] == n.body["request_id"]
    assert initial["allocation_deadline"] > 0
    assert initial["server_id"] is None and initial["result"] == {}
    assert "fixture-original-human-token" not in created.text
    replay = await client.post(NATIVE_PATH, json=n.body)
    assert replay.status_code == 202 and replay.json()["status"] == "retained"
    assert replay.json()["created_at"] == initial["created_at"]

    resume = {"request_id": str(uuid4())}
    resumed = await client.post(path + "/resume", json=resume)
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()["status"] == "resuming"
    assert resumed.json()["resume_request_id"] == resume["request_id"]
    assert resumed.json()["server_id"] == n.server
    assert not resumed.json()["resume_eligible"]
    replay = await client.post(path + "/resume", json=resume)
    assert replay.status_code == 202 and replay.json()["status"] == "retained"

    migration = {"report_digest": digest("pinned migration report")}
    async with n.admin.begin() as conn:
        await conn.execute(
            text(
                "UPDATE palimpsest_native_instances SET sql_journal_json=JSON_SET(sql_journal_json,"
                "'$.migration_report',:migration,'$.composition_report',:composition) WHERE id=:instance"
            ),
            {
                "instance": initial["id"],
                "migration": migration["report_digest"],
                "composition": digest("pinned composition report"),
            },
        )

    general_factory = async_sessionmaker(n.general)
    monkeypatch.setattr(hub_api, "get_session_factory", lambda: general_factory)

    async def resolve_reports(factory, image_id, actor):
        assert factory is general_factory
        assert (actor["user_id"], actor["project_id"], actor["token"]) == (
            USER,
            PROJECT,
            "fixture-original-human-token",
        )
        assert image_id == initial["image_id"] and not outages[-1]
        if not report_readable:
            raise HTTPException(404, "published image not found")
        return {
            "manifest_digest": initial["manifest_digest"],
            "migration": migration,
            "composition": {"report_digest": digest("replaced composition report")},
        }

    monkeypatch.setattr(published_images, "resolve_image", resolve_reports)
    deleted = await client.delete(path)
    assert deleted.status_code == 202 and deleted.json()["status"] == "deleting", deleted.text
    assert deleted.json().get("migration") == (migration if report_readable else None)
    assert "composition" not in deleted.json()
    replay = await client.delete(path)
    assert replay.status_code == 202 and replay.json()["status"] == "deleted"
    assert outages == [False, False, False]
    assert n.calls == ["create", "resume", "delete"]


async def test_held_cleanup_dispatches_during_postcommit_response_outage(native_mariadb, postcommit_fault, monkeypatch):
    test, resource, review = await _held(native_mariadb)
    authorization = _authorization(test, resource, review)
    await authorize_cleanup(test.alice, *authorization)
    claim = _claim(test, authorization[4])
    plan = claim | {
        "action": "delete",
        "journal": {},
        "journal_digest": claim["journal_digest"].removeprefix("sha256:"),
        "cleanup_permit": {"permit": claim["permit"], "operation": claim["old_operation"], "fence": claim["old_fence"]},
    }
    actor = {"project_id": claim["project"], "user_id": claim["actor"]}
    dispatched = []

    async def planned(*args):
        return None, plan

    async def prepared(*args):
        return {}

    async def run(engine, fence, prepared):
        assert prepared["original"] == actor
        await transition(engine, fence, "claim")
        dispatched.append((fence.operation, fence.fence))

    monkeypatch.setattr(runtime, "native_engine", lambda *args, **kwargs: test.api)
    monkeypatch.setattr(runtime, "_plan", planned)
    monkeypatch.setattr(runtime, "_prepare", prepared)
    monkeypatch.setattr(runtime, "_run", run)
    outages = postcommit_fault(test.api, "claim_cleanup")
    background = BackgroundTasks()
    settings = SimpleNamespace(palimpsest_hub_native_sql_enabled=True)

    response = await runtime.mutate(settings, actor, "delete", background, identity=claim["instance"])
    assert response["id"] == claim["instance"] and response["status"] == "deleting"
    assert not response["resume_eligible"]
    assert outages == [True] and dispatched == []
    await background()
    assert outages == [False] and dispatched == [(claim["operation"], claim["old_fence"] + 1)]
