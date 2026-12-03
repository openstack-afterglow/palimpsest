"""Exercise native settlement with real runtime and individually authenticated operator grants."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from palimpsest_hub.native_state_schema import bootstrap_schema, grant_schema_projection
from palimpsest_hub.services import native_state_effects
from palimpsest_hub.services.native_state_connection import NativeStateError, UnknownNativeCommit
from palimpsest_hub.services.native_state_effects import (
    ExecutorFence,
    TerminalOutcome,
    install_transition_routine,
    settle_operation,
    transition,
)
from palimpsest_hub.services.native_state_evidence import digest
from palimpsest_hub.services.native_state_hold import (
    OPERATOR_ROLE,
    install_hold_release,
    reconcile_hold,
    release_no_call_hold,
)


def _uuid():
    return str(uuid4())


async def _seed(db, *, action="create", activate=True):
    ddl_engine = db.engine(db.native)
    api = db.engine(db.native, "palimpsest_native_api")
    alice = db.engine(db.native, "palimpsest_native_op_alice")
    bob = db.engine(db.native, "palimpsest_native_op_bob")
    values = {
        "env": _uuid(),
        "op": _uuid(),
        "owner": _uuid(),
        "worker": _uuid(),
        "deploy": _uuid(),
        "share": _uuid(),
        "image": _uuid(),
        "instance": _uuid(),
        "request": _uuid(),
        "resume": _uuid() if action == "resume" else None,
        "server": _uuid() if action == "resume" else None,
        "run": f"native-{uuid4().hex}",
        "actor": "a" * 32,
        "project": "b" * 32,
        "marker": uuid4().hex,
        "intent": digest({"intent": action}),
        "activation": digest({"action": "activate"}),
        "activation_id": _uuid(),
        "action": action,
        "status": "resuming" if action == "resume" else "creating",
        "journal": '{"checkpoint":"test"}',
    }
    async with ddl_engine.connect() as conn:
        await conn.execute(
            text(f"CREATE TABLE {db.general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
        )
        values["installation"] = await bootstrap_schema(conn, general_database=db.general)
        await grant_schema_projection(conn)
        await install_transition_routine(conn)
        await install_hold_release(conn)
        for name in ("alice", "bob"):
            await conn.execute(text(f"GRANT {OPERATOR_ROLE} TO 'palimpsest_native_op_{name}'@'%'"))
            await conn.execute(text(f"SET DEFAULT ROLE {OPERATOR_ROLE} FOR 'palimpsest_native_op_{name}'@'%'"))
        await conn.commit()
    async with ddl_engine.begin() as conn:
        await conn.execute(text(f"INSERT INTO {db.general}.palimpsest_hub_published_images VALUES (:image)"), values)
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_environments (environment_id,marker,deployment_id,project_id,user_id,"
                "worker_id,share_id,export_path,preparation_generation,grant_id,operation_id,fence,state) VALUES "
                "(:env,:marker,:deploy,:project,:actor,:worker,:share,'/export','generation','grant',:op,1,'owned')"
            ),
            values,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_preparations VALUES "
                "(:env,'generation','credentials',:intent,NULL,'{}',1)"
            ),
            values,
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grants VALUES (:env,'grant',:intent,'{}',"
                "(UNIX_TIMESTAMP()+120)*1000000,(UNIX_TIMESTAMP()+240)*1000000)"
            ),
            values,
        )
        await conn.execute(
            text("INSERT INTO palimpsest_native_grant_usage VALUES (:env,'grant','eligible',0,'{}')"), values
        )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_instances (id,environment_id,preparation_generation,grant_id,run_id,"
                "project_id,created_by,request_id,request_digest,profile,profile_digest,image_id,manifest_digest,"
                "display_name,status,server_id,sql_journal_json,created_at,updated_at) VALUES (:instance,:env,"
                "'generation','grant',:run,:project,:actor,:request,:intent,'native',:intent,:image,:intent,'test',"
                ":status,:server,:journal,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
            ),
            values,
        )
        if values["resume"]:
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_resume_requests (project_id,request_id,instance_id,request_digest,"
                    "approval_digest,created_at) VALUES (:project,:resume,:instance,:intent,:intent,UTC_TIMESTAMP(6))"
                ),
                values,
            )
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_operations (id,environment_id,fence,instance_id,owner_nonce,project_id,"
                "user_id,controller_id,grant_id,action,intent_digest,phase,deadline_us,resume_request_id) "
                "VALUES (:op,:env,1,:instance,:owner,:project,:actor,'controller-a','grant',:action,:intent,"
                "'accepted',(UNIX_TIMESTAMP()+120)*1000000,:resume)"
            ),
            values,
        )
        if activate:
            await conn.execute(
                text(
                    "INSERT INTO palimpsest_native_admin_receipts VALUES "
                    "(:activation_id,:installation,NULL,'fixture','activate',:activation,'{}',1)"
                ),
                values,
            )
        await conn.execute(
            text("UPDATE palimpsest_native_state_schema SET custody_mode='sql_active',activation_receipt=:activation"),
            values,
        )
    fence = ExecutorFence(
        values["env"], values["op"], 1, values["owner"], "controller-a", values["actor"], values["project"]
    )
    journal_hash = "sha256:" + hashlib.sha256(values["journal"].encode()).hexdigest()
    return SimpleNamespace(
        ddl=ddl_engine, api=api, alice=alice, bob=bob, fence=fence, values=values, journal=journal_hash
    )


async def _state(test):
    async with test.ddl.connect() as conn:
        return tuple(
            (
                await conn.execute(
                    text(
                        "SELECT e.state,e.operation_id,o.phase,o.receipt_digest,i.status,i.server_id,r.terminal_status,"
                        "r.terminal_receipt_digest FROM palimpsest_native_environments e JOIN palimpsest_native_operations o "
                        "ON o.environment_id=e.environment_id JOIN palimpsest_native_instances i ON i.id=o.instance_id "
                        "LEFT JOIN palimpsest_native_resume_requests r ON r.request_id=o.resume_request_id"
                    )
                )
            ).one()
        )


@pytest.mark.parametrize("fault", ["none", "stage-ack", "final-ack", "final-rollback", "final-incomplete"])
async def test_two_phase_settlement_exact_resume_receipt(native_mariadb, monkeypatch, fault):
    test = await _seed(native_mariadb, action="resume")
    fence = test.fence
    server = test.values["server"]
    outcome = TerminalOutcome("retained", server, evidence_digest=test.journal)
    await transition(test.api, fence, "claim")
    binding, key = digest({"server": server}), digest({"effect": "resume"})
    await transition(test.api, fence, "arm", sequence=1, action="nova-resume", key=key, binding=binding)
    await transition(
        test.api,
        fence,
        "checkpoint",
        sequence=1,
        key=key,
        binding=binding,
        resource=server,
        receipt=digest({"result": "confirmed"}),
        result_state="confirmed",
    )
    with pytest.raises(NativeStateError):
        await settle_operation(test.api, fence, TerminalOutcome("retained", server, evidence_digest=key))
    original = native_state_effects.acknowledged_transaction
    calls = 0

    async def lose_ack(engine, operation):
        nonlocal calls
        calls += 1
        if calls == 2:
            state = await _state(test)
            assert state == ("settling", fence.operation, "settling", None, "resuming", server, None, None)
            if fault == "final-rollback":
                # Run as API, then lose the connection before the terminal commit.
                async with engine.connect() as connection, connection.begin():
                    await operation(connection)
                    raise UnknownNativeCommit("test lost commit acknowledgement")
        result = await original(engine, operation)
        if (calls == 1 and fault == "stage-ack") or (calls == 2 and fault in {"final-ack", "final-incomplete"}):
            if fault == "final-incomplete":
                # Model a partial receipt, never authorize runtime with this fixture principal.
                async with test.ddl.begin() as conn:
                    await conn.execute(
                        text("UPDATE palimpsest_native_resume_requests SET terminal_receipt_digest=NULL")
                    )
            raise UnknownNativeCommit("test lost commit acknowledgement")
        return result

    monkeypatch.setattr(native_state_effects, "acknowledged_transaction", lose_ack)
    if fault in {"stage-ack", "final-rollback", "final-incomplete"}:
        with pytest.raises(NativeStateError):
            await settle_operation(test.api, fence, outcome)
        state = await _state(test)
        if fault == "final-incomplete":
            assert state[:3] == ("ready", None, "settled") and state[-1] is None
        else:
            assert state == ("settling", fence.operation, "settling", None, "resuming", server, None, None)
    else:
        receipt = await settle_operation(test.api, fence, outcome)
        assert json.loads(receipt.document)["resume_request"] == test.values["resume"]
        assert await _state(test) == (
            "ready",
            None,
            "settled",
            receipt.digest,
            "retained",
            server,
            "retained",
            receipt.digest,
        )
    assert calls == (1 if fault == "stage-ack" else 2)


async def test_hold_release_requires_activation_receipt(native_mariadb):
    test = await _seed(native_mariadb, activate=False)
    fence = test.fence
    evidence = digest("reviewed evidence")
    identity = (fence.environment, fence.operation, fence.fence, _uuid(), evidence, evidence)
    with pytest.raises(NativeStateError):
        await release_no_call_hold(test.alice, *identity)
    with pytest.raises(NativeStateError):
        await reconcile_hold(
            test.alice, *identity, [], TerminalOutcome("deleted", evidence_digest=test.journal), resources=[]
        )
    assert await _state(test) == ("owned", fence.operation, "accepted", None, "creating", None, None, None)


async def test_operator_records_exact_evidence_then_releases_only_after_absence(native_mariadb):
    test = await _seed(native_mariadb)
    fence = test.fence
    provider = _uuid()
    key, binding, readback, spool = (digest(name) for name in ("key", "binding", "readback", "spool receipt"))
    effect = {
        "sequence": 1,
        "one_shot_key": key,
        "binding_digest": binding,
        "state": "confirmed",
        "provider_id": provider,
        "outcome_evidence": readback,
        "spool_receipt": spool,
    }
    resource = {
        "kind": "port",
        "role": "bootstrap",
        "incarnation": 1,
        "binding_digest": binding,
        "state": "confirmed",
        "provider_id": provider,
        "outcome_evidence": readback,
    }
    await transition(test.api, fence, "claim")
    await transition(test.api, fence, "arm", sequence=1, action="port-create", key=key, binding=binding)
    async with test.ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_resources VALUES "
                "(:env,'port','bootstrap',1,:run,NULL,'uncertain',:binding,NULL)"
            ),
            test.values | {"binding": binding},
        )
    await transition(test.api, fence, "hold")
    process, review = digest("process exit"), digest("review")
    identity = (fence.environment, fence.operation, fence.fence, _uuid(), process, review)
    outcome = TerminalOutcome("deleted", evidence_digest=test.journal)
    for account, effects, resources in (
        (test.api, [effect], [resource]),
        (test.alice, [effect | {"binding_digest": key}], [resource]),
        (test.alice, [effect], [resource]),
    ):
        with pytest.raises(NativeStateError):
            await reconcile_hold(account, *identity, effects, outcome, resources=resources)
    with pytest.raises(NativeStateError):
        await release_no_call_hold(test.alice, *identity)
    async with test.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT state FROM palimpsest_native_effects")) == "armed"
        assert await conn.scalar(text("SELECT state FROM palimpsest_native_resources")) == "uncertain"
    receipt = await reconcile_hold(test.alice, *identity, [effect], None, resources=[resource])
    assert await reconcile_hold(test.alice, *identity, [effect], None, resources=[resource]) == receipt
    with pytest.raises(NativeStateError):
        await reconcile_hold(test.bob, *identity, [effect], None, resources=[resource])
    assert await _state(test) == ("held", fence.operation, "held", None, "held", None, None, None)
    release_id = _uuid()
    release = await reconcile_hold(
        test.bob,
        fence.environment,
        fence.operation,
        fence.fence,
        release_id,
        process,
        review,
        [],
        outcome,
        resources=[resource | {"state": "absent", "outcome_evidence": digest("exact absence")}],
    )
    state = await _state(test)
    assert state[:3] == ("ready", None, "settled") and state[4:] == ("deleted", None, None, None)
    async with test.ddl.connect() as conn:
        actor, evidence = (
            await conn.execute(
                text("SELECT actor,evidence_json FROM palimpsest_native_admin_receipts WHERE receipt_digest=:digest"),
                {"digest": receipt},
            )
        ).one()
        assert actor == "palimpsest_native_op_alice"
        audit = json.loads(evidence)
        assert audit["process_termination"] == process and audit["review_evidence"] == review
        assert audit["effects"][0]["spool_receipt"] == spool
        assert audit["effects"][0]["before"] == "armed" and audit["effects"][0]["after"] == "confirmed"
        assert audit["after"]["environment"] == "held" and audit["minimum_retention_days"] == 90
        terminal = json.loads(await conn.scalar(text("SELECT settlement_json FROM palimpsest_native_operations")))
        assert terminal["review_digest"] == release
        assert await conn.scalar(text("SELECT state FROM palimpsest_native_resources")) == "absent"
