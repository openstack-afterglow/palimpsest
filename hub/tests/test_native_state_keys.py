from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import DBAPIError

from palimpsest_hub.native_state_schema import bootstrap_schema, grant_schema_projection
from palimpsest_hub.services.native_state_connection import NATIVE_API, NativeStateError
from palimpsest_hub.services.native_state_evidence import (
    JournalBinding,
    NativeEvidenceError,
    canonical_json,
    digest,
)
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE
from palimpsest_hub.services.native_state_keys import install_key_routine, journal_cipher, rotate_journal_key

_ALICE = "palimpsest_native_op_alice"
_BOB = "palimpsest_native_op_bob"


def _uuid():
    return str(uuid4())


@pytest.fixture
async def key_ledger(native_mariadb):
    db = native_mariadb
    ddl = db.engine(db.native)
    async with ddl.connect() as conn:
        await conn.execute(
            text(f"CREATE TABLE {db.general}.palimpsest_hub_published_images (id CHAR(36) PRIMARY KEY) ENGINE=InnoDB")
        )
        installation = await bootstrap_schema(conn, general_database=db.general)
        await grant_schema_projection(conn)
        await install_key_routine(conn)
        for name in (_ALICE, _BOB):
            await conn.execute(text(f"GRANT {OPERATOR_ROLE} TO '{name}'@'%'"))
            await conn.execute(text(f"SET DEFAULT ROLE {OPERATOR_ROLE} FOR '{name}'@'%'"))
        await conn.commit()
    return db, ddl, installation


async def _seed_run(db, ddl, v):
    async with ddl.begin() as conn:
        await conn.execute(text(f"INSERT INTO {db.general}.palimpsest_hub_published_images VALUES (:image)"), v)
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_environments (environment_id,marker,deployment_id,project_id,user_id,"
                "worker_id,share_id,export_path,state) VALUES (:env,:marker,:deploy,:project,:user,:worker,:share,'/share','ready')"
            ),
            v,
        )
        await conn.execute(
            text("INSERT INTO palimpsest_native_preparations VALUES (:env,'p','c',:intent,NULL,'{}',1)"), v
        )
        await conn.execute(text("INSERT INTO palimpsest_native_grants VALUES (:env,'g',:intent,'{}',1,2)"), v)
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_instances (id,environment_id,preparation_generation,grant_id,run_id,"
                "project_id,created_by,request_id,request_digest,profile,profile_digest,image_id,manifest_digest,"
                "display_name,status,sql_journal_json,protected_command,protected_nonce,created_at,updated_at) "
                "VALUES (:instance,:env,'p','g',:run,:project,:user,:request,:intent,'native',:intent,:image,:intent,"
                "'fixture','deleted',JSON_OBJECT('journal_epoch',1),:command,:nonce,UTC_TIMESTAMP(6),UTC_TIMESTAMP(6))"
            ),
            v,
        )


def _run_values(command=None, nonce=None):
    return dict(
        env=_uuid(),
        marker=uuid4().hex,
        deploy=_uuid(),
        worker=_uuid(),
        share=_uuid(),
        image=_uuid(),
        instance=_uuid(),
        request=_uuid(),
        run=f"native-{uuid4().hex}",
        user="a" * 32,
        project="b" * 32,
        intent=digest({"fixture": 1}),
        command=command,
        nonce=nonce,
    )


@pytest.mark.asyncio
async def test_key_rotation_audits_exact_ciphertexts_and_enforces_read_write_epochs(
    key_ledger, native_private_tmp_path
):
    db, ddl, installation = key_ledger
    alice, bob, api = (db.engine(db.native, user) for user in (_ALICE, _BOB, NATIVE_API))
    errors = []
    event.listen(alice.sync_engine, "handle_error", lambda context: errors.append(str(context.original_exception)))
    journal_root = native_private_tmp_path / "journal"
    journal_root.mkdir(mode=0o700)
    material = {"key-a": b"a" * 32, "key-b": b"b" * 32, "key-c": b"c" * 32}
    for key, raw in material.items():
        path = journal_root / f"{key}.key"
        path.touch(mode=0o600)
        path.write_text(raw.hex(), encoding="ascii")

    async def rotate(engine, epoch, key, receipt=None, *, actor=None):
        return await rotate_journal_key(
            engine,
            installation=installation,
            expected_epoch=epoch,
            key_id=key,
            receipt_id=receipt or _uuid(),
            actor=actor,
        )

    with pytest.raises(NativeStateError):
        await rotate(api, 1, "key-a")
    with pytest.raises(NativeStateError):
        await rotate(db.engine(db.native, "palimpsest_native_admin"), 1, "key-a")
    with pytest.raises(NativeStateError):
        await rotate(bob, 1, "key-a", actor=_ALICE)
    first_receipt = _uuid()
    first_digest = await rotate(alice, 1, "key-a", first_receipt, actor=_ALICE)

    v = _run_values()
    binding = JournalBinding(installation, v["env"], v["project"], v["run"], "command", 1, 1)
    nonce_binding = replace(binding, purpose="correlation_nonce")
    async with api.connect() as conn:
        original = await journal_cipher(
            conn, active_key_id="key-a", installation=installation, epoch=1, secrets_root=native_private_tmp_path
        )
    command, nonce = ["printf", "private"], "a" * 32
    command_box, nonce_box = original.encrypt(binding, command), original.encrypt(nonce_binding, nonce)
    v["command"], v["nonce"] = (canonical_json(box).decode() for box in (command_box, nonce_box))
    await _seed_run(db, ddl, v)
    # The other field and a different randomized ciphertext for the same binding
    # must both remain ineligible, even when AES-GCM would authenticate the latter.
    substitute = original.encrypt(binding, command)
    assert substitute != command_box
    receipt = _uuid()
    try:
        rotation_digest = await rotate(alice, 1, "key-b", receipt)
    except NativeStateError:
        pytest.fail(errors[-1])
    assert await rotate(alice, 1, "key-a", first_receipt) == first_digest
    assert await rotate(alice, 1, "key-b", receipt) == rotation_digest
    with pytest.raises(NativeStateError):
        await rotate(bob, 1, "key-b", receipt)
    with pytest.raises(NativeStateError):
        await rotate(alice, 1, "key-c", receipt)
    with pytest.raises(NativeStateError):
        await rotate(alice, 1, "key-c")
    with pytest.raises(NativeStateError):
        await rotate(alice, 2, "key-a")

    async with ddl.connect() as conn:
        inventory = (
            await conn.execute(
                text(
                    "SELECT epoch,instance_id,purpose,field_version,environment_id,project_id,run_id,ciphertext_sha256 "
                    "FROM palimpsest_native_retired_ciphertexts ORDER BY purpose"
                )
            )
        ).all()
        assert inventory == [
            (
                1,
                v["instance"],
                purpose,
                1,
                v["env"],
                v["project"],
                v["run"],
                hashlib.sha256(v[column].encode()).hexdigest(),
            )
            for purpose, column in (("command", "command"), ("correlation_nonce", "nonce"))
        ]
        keys = (
            await conn.execute(
                text(
                    "SELECT epoch,key_id,cutoff,activated_receipt_id,retirement_receipt_id "
                    "FROM palimpsest_native_journal_keys ORDER BY epoch"
                )
            )
        ).all()
        assert keys == [(1, "key-a", 1, first_receipt, receipt), (2, "key-b", None, receipt, None)]
        audit = (
            await conn.execute(
                text(
                    "SELECT actor,receipt_digest,evidence_json FROM palimpsest_native_admin_receipts WHERE receipt_id=:receipt"
                ),
                {"receipt": receipt},
            )
        ).one()
        assert audit[:2] == (_ALICE, rotation_digest)
        assert json.loads(audit.evidence_json) == {
            "prior_epoch": 1,
            "retired_key": "key-a",
            "retired_field_cutoff": 1,
            "retired_field_count": 2,
            "active_epoch": 2,
            "active_key": "key-b",
        }

    args = dict(
        installation=installation,
        active_key_id="key-b",
        epoch=1,
        instance_id=v["instance"],
        secrets_root=native_private_tmp_path,
    )
    async with api.connect() as conn:
        rotated = await journal_cipher(conn, **args, bindings=[(binding, v["command"])])
        assert rotated.decrypt(binding, command_box) == command
        for wrong_binding, wrong_box in (
            (nonce_binding, nonce_box),
            (replace(binding, field_version=2), command_box),
            (binding, substitute),
        ):
            with pytest.raises(NativeEvidenceError, match="not eligible"):
                rotated.decrypt(wrong_binding, wrong_box)
        with pytest.raises(NativeEvidenceError, match="epoch"):
            rotated.encrypt(binding, command)
        assert rotated.encrypt(replace(binding, epoch=2), command)["key_id"] == "key-b"
        with pytest.raises(NativeEvidenceError, match="epoch"):
            await journal_cipher(conn, **(args | {"active_key_id": "key-a"}))
        for wrong_binding, raw in (
            (replace(binding, environment=_uuid()), v["command"]),
            (nonce_binding, v["command"]),
            (binding, canonical_json(substitute).decode()),
            (binding, v["command"] + " "),
        ):
            with pytest.raises(NativeEvidenceError, match="not eligible"):
                await journal_cipher(conn, **args, bindings=[(wrong_binding, raw)])
        with pytest.raises(NativeEvidenceError, match="not eligible"):
            await journal_cipher(conn, **(args | {"instance_id": _uuid()}), bindings=[(binding, v["command"])])
        with pytest.raises(DBAPIError):
            await conn.execute(text("UPDATE palimpsest_native_journal_keys SET cutoff=NULL"))
    async with alice.connect() as conn:
        with pytest.raises(DBAPIError):
            await conn.execute(text("INSERT INTO palimpsest_native_journal_keys (epoch,key_id) VALUES (9,'bad')"))

    # A later rotation validates all previously retired ciphertexts, not just its own epoch.
    async with ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET protected_nonce=NULL WHERE id=:instance"), v)
    with pytest.raises(NativeStateError):
        await rotate(alice, 2, "key-c")
    async with ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET protected_nonce=:nonce WHERE id=:instance"), v)
    await rotate(alice, 2, "key-c")
    async with api.connect() as conn:
        again = await journal_cipher(
            conn, **(args | {"active_key_id": "key-c"}), bindings=[(nonce_binding, v["nonce"])]
        )
        assert again.decrypt(nonce_binding, nonce_box) == nonce


@pytest.mark.asyncio
async def test_key_rotation_requires_drain_and_leaves_no_partial_receipt(key_ledger):
    db, ddl, installation = key_ledger
    alice = db.engine(db.native, _ALICE)
    args = dict(installation=installation, expected_epoch=1, key_id="a", receipt_id=_uuid())
    await rotate_journal_key(alice, **args)
    v = _run_values()
    v.update(op=_uuid(), owner=_uuid())
    await _seed_run(db, ddl, v)
    rotate = args | {"key_id": "b", "receipt_id": _uuid()}

    async def refused(statement):
        async with alice.connect() as conn:
            with pytest.raises(DBAPIError, match="requires drained runs and effects"):
                await conn.execute(
                    text(
                        "CALL palimpsest_native_rotate_journal_key(:installation,:expected_epoch,:key_id,:receipt_id,NULL)"
                    ),
                    rotate,
                )
        async with ddl.begin() as conn:
            assert await conn.scalar(text("SELECT journal_epoch FROM palimpsest_native_state_schema")) == 1
            assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_admin_receipts")) == 1
            assert await conn.scalar(text("SELECT COUNT(*) FROM palimpsest_native_retired_ciphertexts")) == 0
            await conn.execute(text(statement), v)

    async with ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET status='retained' WHERE id=:instance"), v)
    await refused("UPDATE palimpsest_native_instances SET status='held' WHERE id=:instance")
    await refused("UPDATE palimpsest_native_instances SET status='deleted' WHERE id=:instance")
    async with ddl.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_environments SET state='held' WHERE environment_id=:env"), v)
    await refused("UPDATE palimpsest_native_environments SET state='ready' WHERE environment_id=:env")
    async with ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_operations (id,environment_id,fence,instance_id,owner_nonce,project_id,"
                "user_id,controller_id,grant_id,action,intent_digest,phase,deadline_us) "
                "VALUES (:op,:env,1,:instance,:owner,:project,:user,'c','g','create',:intent,'accepted',1)"
            ),
            v,
        )
    await refused("UPDATE palimpsest_native_operations SET phase='settled' WHERE id=:op")
    async with ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_effects "
                "(operation_id,effect_seq,one_shot_key,binding_digest,action,state,created_us) "
                "VALUES (:op,1,:intent,:intent,'nova','armed',1)"
            ),
            v,
        )
    await refused("UPDATE palimpsest_native_effects SET state='uncertain' WHERE operation_id=:op")
    await refused("UPDATE palimpsest_native_effects SET state='no_call' WHERE operation_id=:op")
    async with ddl.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO palimpsest_native_resources "
                "(environment_id,kind,role,incarnation,run_id,state,binding_digest) "
                "VALUES (:env,'nova_servers','server',1,:run,'confirmed',:intent)"
            ),
            v,
        )
    await refused("UPDATE palimpsest_native_resources SET state='absent' WHERE environment_id=:env")
    await rotate_journal_key(alice, **rotate)
