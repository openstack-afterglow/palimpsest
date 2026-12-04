"""Disposable MariaDB contracts for exact held-run cleanup and local spool evidence."""

import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from test_native_state_settlement import _seed, _uuid

from palimpsest_hub.services import native_state_cleanup
from palimpsest_hub.services.native_state_cleanup import (
    authorize_cleanup,
    claim_cleanup,
    cleanup_permit,
    install_cleanup_routines,
)
from palimpsest_hub.services.native_state_connection import NativeStateError, UnknownNativeCommit
from palimpsest_hub.services.native_state_effects import transition
from palimpsest_hub.services.native_state_evidence import EffectReceipt, ReceiptSpool, canonical_json, digest
from palimpsest_hub.services.native_state_hold import reconcile_hold


async def _held(db, *, unresolved=False):
    test = await _seed(db)
    fence, v = test.fence, test.values
    provider = _uuid()
    resource = {
        "kind": "native_ports",
        "role": v["run"],
        "incarnation": 1,
        "binding_digest": digest("exact planned resource"),
        "state": "confirmed",
        "provider_id": provider,
        "outcome_evidence": digest("fresh typed port readback"),
    }
    approval = canonical_json(
        {
            "environment": v["env"],
            "preparation_generation": "generation",
            "actions": ["cleanup", "cpu"],
            "project_id": v["project"],
            "user_id": v["actor"],
        }
    ).decode()
    async with test.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grants SET approval_json=:approval"), {"approval": approval})
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_resources VALUES "
                "(:env,'native_ports',:run,1,:run,NULL,'planned',:binding,:evidence)"
            ),
            v
            | {
                "binding": resource["binding_digest"],
                "evidence": canonical_json({"id": None, "status": "creating", "project_id": v["project"]}).decode(),
            },
        )
    async with test.ddl.begin() as conn:
        await install_cleanup_routines(conn)
    await transition(test.api, fence, "claim")
    effect = {
        "sequence": 1,
        "one_shot_key": digest("exact one-shot key"),
        "binding_digest": digest("provider dispatch facts"),
        "state": "confirmed",
        "provider_id": provider,
        "outcome_evidence": digest("fresh exact provider ID"),
        "spool_receipt": None,
    }
    # Create was armed before revocation; cleanup may proceed in the reviewed grant's live tail.
    await transition(
        test.api,
        fence,
        "arm",
        sequence=1,
        key=effect["one_shot_key"],
        binding=effect["binding_digest"],
        action="port-create",
    )
    async with test.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='revoked'"))
    await transition(test.api, fence, "hold")
    identity = (
        fence.environment,
        fence.operation,
        fence.fence,
        _uuid(),
        digest("executor terminated"),
        digest("review"),
    )
    review = await reconcile_hold(test.alice, *identity, [] if unresolved else [effect], None, resources=[resource])
    return test, resource, review


def _authorization(test, resource, review):
    fence = test.fence
    return (
        fence.environment,
        fence.operation,
        fence.fence,
        review,
        _uuid(),
        "grant",
        test.values["intent"],
        [resource],
    )


def _claim(test, permit):
    return {
        "environment": test.fence.environment,
        "instance": test.values["instance"],
        "permit": permit,
        "old_operation": test.fence.operation,
        "old_fence": test.fence.fence,
        "operation": _uuid(),
        "owner": _uuid(),
        "controller": "controller-b",
        "actor": test.fence.actor,
        "project": test.fence.project,
        "installation": test.values["installation"],
        "journal_digest": test.journal,
        "profile_digest": test.values["intent"],
        "grant_digest": test.values["intent"],
    }


async def test_exact_cleanup_claim_fences_original_and_scopes_arm(native_mariadb):
    test, resource, review = await _held(native_mariadb)
    arguments = _authorization(test, resource, review)
    with pytest.raises(NativeStateError):
        await authorize_cleanup(test.api, *arguments)
    with pytest.raises(NativeStateError):
        await authorize_cleanup(test.alice, *arguments[:-1], [resource | {"provider_id": _uuid()}])
    permit_digest = await authorize_cleanup(test.alice, *arguments)
    assert await authorize_cleanup(test.alice, *arguments) == permit_digest
    with pytest.raises(NativeStateError):
        await authorize_cleanup(test.bob, *arguments)
    values = _claim(test, arguments[4])
    async with test.api.connect() as conn:
        assert await cleanup_permit(conn, values["environment"], values["instance"]) == {
            "permit": values["permit"],
            "operation": values["old_operation"],
            "fence": values["old_fence"],
            "grant_id": "grant",
            "grant_digest": values["grant_digest"],
        }
    for key, wrong in {
        "actor": "d" * 32,
        "old_operation": _uuid(),
        "old_fence": 2,
        "installation": _uuid(),
        "journal_digest": digest("stale journal"),
        "profile_digest": digest("stale profile"),
        "grant_digest": digest("changed approval"),
    }.items():
        with pytest.raises(NativeStateError):
            await claim_cleanup(test.api, **(values | {key: wrong}))
    admitted = await claim_cleanup(test.api, **values)
    assert (admitted.verdict, admitted.instance_id, admitted.fence) == ("accepted", values["instance"], 2)
    async with test.api.connect() as conn:
        assert await cleanup_permit(conn, values["environment"], values["instance"]) is None
    with pytest.raises(NativeStateError):
        await claim_cleanup(test.api, **values)
    with pytest.raises(NativeStateError):
        await transition(test.api, test.fence, "claim")
    async with test.ddl.connect() as conn:
        rows = (
            await conn.execute(text("SELECT id,phase,receipt_digest FROM palimpsest_native_operations ORDER BY fence"))
        ).all()
        assert rows == [(values["old_operation"], "held", None), (values["operation"], "accepted", None)]
        document = json.loads(
            await conn.scalar(
                text("SELECT evidence_json FROM palimpsest_native_admin_receipts WHERE receipt_id=:id"),
                {"id": values["operation"]},
            )
        )
        assert (document["old_operation"], document["old_fence"], document["permit_digest"]) == (
            values["old_operation"],
            1,
            permit_digest,
        )
        assert (
            await conn.scalar(
                text("SELECT COUNT(*) FROM palimpsest_native_admin_receipts WHERE receipt_digest=:review"),
                {"review": review},
            )
            == 1
        )
    fence = replace(
        test.fence,
        operation=values["operation"],
        owner=values["owner"],
        controller=values["controller"],
        fence=admitted.fence,
    )
    await transition(test.api, fence, "claim")
    provider = resource["provider_id"]
    binding = digest(
        {
            "action": "port-delete",
            "run": test.values["run"],
            "facts": {"resource_id": provider, "run_id": test.values["run"]},
        }
    )
    assert document["scope"] == [{"action": "port-delete", "binding_digest": binding, "provider_id": provider}]
    for action, attempted_binding, attempted_provider in [
        ("volume-delete", binding, provider),
        ("port-delete", digest("foreign facts"), provider),
        ("port-delete", binding, _uuid()),
        ("port-delete", binding, None),
    ]:
        with pytest.raises(NativeStateError):
            await transition(
                test.api,
                fence,
                "arm",
                sequence=1,
                key=digest("delete"),
                action=action,
                binding=attempted_binding,
                resource=attempted_provider,
            )
    await transition(
        test.api,
        fence,
        "arm",
        sequence=1,
        key=digest("delete"),
        action="port-delete",
        binding=binding,
        resource=provider,
    )
    with pytest.raises(NativeStateError):
        await transition(
            test.api,
            fence,
            "checkpoint",
            sequence=1,
            key=digest("delete"),
            binding=binding,
            resource=_uuid(),
            receipt=digest("readback"),
            result_state="absent",
        )
    await transition(
        test.api,
        fence,
        "checkpoint",
        sequence=1,
        key=digest("delete"),
        binding=binding,
        resource=provider,
        receipt=digest("readback"),
        result_state="absent",
    )


async def test_cleanup_rejects_unresolved_effect_even_with_extant_resource(native_mariadb):
    test, resource, review = await _held(native_mariadb, unresolved=True)
    with pytest.raises(NativeStateError):
        await authorize_cleanup(test.alice, *_authorization(test, resource, review))


async def test_unknown_cleanup_claim_cannot_be_replayed(native_mariadb, monkeypatch):
    test, resource, review = await _held(native_mariadb)
    arguments = _authorization(test, resource, review)
    await authorize_cleanup(test.alice, *arguments)
    values = _claim(test, arguments[4])
    original = native_state_cleanup.acknowledged_transaction

    async def lose_ack(engine, operation):
        await original(engine, operation)
        raise UnknownNativeCommit("test lost cleanup acknowledgement")

    monkeypatch.setattr(native_state_cleanup, "acknowledged_transaction", lose_ack)
    with pytest.raises(UnknownNativeCommit):
        await claim_cleanup(test.api, **values)
    monkeypatch.setattr(native_state_cleanup, "acknowledged_transaction", original)
    with pytest.raises(NativeStateError):
        await claim_cleanup(test.api, **(values | {"operation": _uuid(), "owner": _uuid()}))
    async with test.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_operations")) == 2
        assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_effects")) == 1


async def test_linked_cleanup_consumes_only_reviewed_live_grant(native_mariadb):
    test, resource, review = await _held(native_mariadb)
    values = test.values
    alternate_digest = digest("linked cleanup grant")
    async with test.ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_grants SELECT environment_id,'linked',:digest,"
                "JSON_SET(approval_json,'$.cleanup_of_grant_id','grant','$.actions',JSON_ARRAY('cleanup')),"
                "expires_us,cleanup_expires_us FROM palimpsest_native_grants WHERE grant_id='grant'"
            ),
            {"digest": alternate_digest},
        )
        await conn.execute(
            text("INSERT INTO palimpsest_native_grant_usage VALUES (:env,'linked','eligible',0,'{}')"), values
        )
    arguments = _authorization(test, resource, review)
    await authorize_cleanup(test.alice, *arguments[:5], "linked", alternate_digest, [resource])
    claim = _claim(test, arguments[4]) | {"grant_digest": alternate_digest}
    async with test.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='suspended' WHERE grant_id='linked'"))
    async with test.api.connect() as conn:
        assert await cleanup_permit(conn, claim["environment"], claim["instance"]) is None
    with pytest.raises(NativeStateError):
        await claim_cleanup(test.api, **claim)
    async with test.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='eligible' WHERE grant_id='linked'"))
    await claim_cleanup(test.api, **claim)
    async with test.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT grant_id FROM palimpsest_native_instances")) == "grant"
        assert (
            await conn.scalar(text("SELECT grant_id FROM palimpsest_native_operations WHERE action='cleanup'"))
            == "linked"
        )


async def test_cleanup_claim_preserves_reviewed_absent_server_identity(native_mariadb):
    test, resource, _ = await _held(native_mariadb)
    server, binding = _uuid(), digest("sealed server ownership")
    absent = resource | {
        "kind": "native_servers",
        "binding_digest": binding,
        "state": "absent",
        "provider_id": server,
    }
    async with test.ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET server_id=:server"), {"server": server})
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_resources VALUES "
                "(:env,'native_servers',:run,1,:run,:server,'confirmed',:binding,NULL)"
            ),
            test.values | {"server": server, "binding": binding},
        )
    fence = test.fence
    review = await reconcile_hold(
        test.alice,
        fence.environment,
        fence.operation,
        fence.fence,
        _uuid(),
        digest("terminated"),
        digest("review"),
        [],
        None,
        resources=[absent, resource],
    )
    arguments = _authorization(test, resource, review)
    await authorize_cleanup(test.alice, *arguments)
    claim = _claim(test, arguments[4])
    await claim_cleanup(test.api, **claim)
    async with test.ddl.connect() as conn:
        assert await conn.scalar(text("SELECT server_id FROM palimpsest_native_instances")) is None
        assert (
            await conn.scalar(
                text(
                    "SELECT provider_id FROM palimpsest_native_resources WHERE kind='native_servers' AND state='absent'"
                )
            )
            == server
        )
        assert (
            await conn.scalar(
                text(
                    "SELECT JSON_VALUE(evidence_json,'$.absent_server') FROM palimpsest_native_admin_receipts "
                    "WHERE receipt_id=:operation"
                ),
                claim,
            )
            == server
        )


async def test_worker_scope_is_bound_to_sealed_run_and_preparation(native_mariadb):
    test, resource, _ = await _held(native_mariadb)
    run, cert = test.values["run"], "a" * 64
    remote = "/var/lib/palimpsest/worker/generation-test"
    journal = canonical_json({"run": {"run_id": run, "enrollment_intent": True, "client_cert_sha256": cert}}).decode()
    async with test.ddl.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_native_instances SET sql_journal_json=:journal"), {"journal": journal}
        )
        await conn.execute(
            text("UPDATE palimpsest_native_preparations SET evidence_json=:prep"),
            {"prep": canonical_json({"remote": remote}).decode()},
        )
    fence = test.fence
    review = await reconcile_hold(
        test.alice,
        fence.environment,
        fence.operation,
        fence.fence,
        _uuid(),
        digest("terminated"),
        digest("review"),
        [],
        None,
        resources=[resource],
    )
    arguments = _authorization(test, resource, review)
    worker = {
        "enrollment-revoke": digest("exact enrollment readback"),
        "carrier-remove": digest("exact carrier readback"),
    }
    await authorize_cleanup(test.alice, *arguments, worker_effects=worker)
    claim = _claim(test, arguments[4]) | {"journal_digest": "sha256:" + hashlib.sha256(journal.encode()).hexdigest()}
    admitted = await claim_cleanup(test.api, **claim)
    fence = replace(
        fence, operation=claim["operation"], owner=claim["owner"], controller=claim["controller"], fence=admitted.fence
    )
    await transition(test.api, fence, "claim")
    binding = digest(
        {
            "action": "enrollment-revoke",
            "run": run,
            "facts": {"run_id": run, "path": f"{remote}/enrollments/{run}.json", "client_cert_sha256": cert},
        }
    )
    with pytest.raises(NativeStateError):
        await transition(
            test.api,
            fence,
            "arm",
            sequence=1,
            key=digest("wrong"),
            action="enrollment-revoke",
            binding=digest("other certificate"),
        )
    await transition(
        test.api, fence, "arm", sequence=1, key=digest("correct"), action="enrollment-revoke", binding=binding
    )


async def test_cleanup_never_rearms_prior_delete_of_extant_resource(native_mariadb):
    test, resource, review = await _held(native_mariadb)
    with pytest.raises(NativeStateError):
        await authorize_cleanup(
            test.alice, *_authorization(test, resource, review), worker_effects={"carrier-remove": None}
        )
    async with test.ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_effects VALUES "
                "(:op,2,:key,:binding,'port-delete','confirmed',:provider,:receipt,1)"
            ),
            test.values
            | {
                "key": digest("previous delete"),
                "binding": digest("previous facts"),
                "provider": resource["provider_id"],
                "receipt": digest("earlier delete outcome"),
            },
        )
    with pytest.raises(NativeStateError):
        await authorize_cleanup(test.alice, *_authorization(test, resource, review))


@pytest.mark.parametrize(
    "fault",
    [
        None,
        "missing",
        "digest",
        "symlink",
        "mode",
        "installation",
        "environment",
        "operation",
        "fence",
        "effect",
        "controller",
        "binding_digest",
        "resource_id",
        "response_class",
    ],
)
async def test_spool_reconciliation_binds_exact_reviewed_bytes(native_mariadb, native_private_tmp_path, fault):
    test = await _seed(native_mariadb)
    fence = test.fence
    provider, key, binding = _uuid(), digest("key"), digest("facts")
    await transition(test.api, fence, "claim")
    await transition(test.api, fence, "arm", sequence=1, key=key, binding=binding, action="port-create")
    await transition(test.api, fence, "hold")
    session = EffectReceipt(
        test.values["installation"],
        fence.environment,
        fence.operation,
        1,
        1,
        fence.controller,
        binding,
        None,
        provider,
        "assigned",
    )
    mismatch = {
        "installation": _uuid(),
        "environment": _uuid(),
        "operation": _uuid(),
        "fence": 2,
        "effect": 2,
        "controller": "controller-b",
        "binding_digest": digest("wrong facts"),
        "resource_id": _uuid(),
        "response_class": "uncertain",
    }
    if fault in mismatch:
        session = replace(session, **{fault: mismatch[fault]})

    spool = ReceiptSpool(native_private_tmp_path, SimpleNamespace(verify=lambda *args: None))
    path = native_private_tmp_path / f"{fence.operation}-1-1.json"
    if fault in {None, "digest"}:
        claimed = spool.record(session)
        raw = path.read_bytes()
        if fault == "digest":
            path.write_bytes(raw.replace(b"assigned", b"assigneD", 1))
    else:
        raw = session.encode()
        claimed = "sha256:" + hashlib.sha256(raw).hexdigest()
        if fault != "missing":
            output = native_private_tmp_path / "foreign" if fault == "symlink" else path
            output.write_bytes(raw)
            output.chmod(0o644 if fault == "mode" else 0o600)
            if fault == "symlink":
                path.symlink_to(output)
    identity = (fence.environment, fence.operation, 1, _uuid(), digest("termination"), digest("operator review"))
    effects = [
        {
            "sequence": 1,
            "one_shot_key": key,
            "binding_digest": binding,
            "state": "confirmed",
            "provider_id": provider,
            "outcome_evidence": digest("fresh exact readback"),
            "spool_receipt": claimed,
        }
    ]
    if fault is None:
        receipt = await reconcile_hold(test.alice, *identity, effects, None, resources=[], spool=spool)
        assert path.read_bytes() == raw
        async with test.ddl.connect() as conn:
            audit = json.loads(
                await conn.scalar(
                    text("SELECT evidence_json FROM palimpsest_native_admin_receipts WHERE receipt_digest=:digest"),
                    {"digest": receipt},
                )
            )
            assert audit["effects"][0]["spool_receipt"] == claimed
            assert audit["effects"][0]["provider_id"] == provider
    else:
        with pytest.raises(NativeStateError):
            await reconcile_hold(test.alice, *identity, effects, None, resources=[], spool=spool)
        async with test.ddl.connect() as conn:
            assert await conn.scalar(text("SELECT state FROM palimpsest_native_effects")) == "armed"
