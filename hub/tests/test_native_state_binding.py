"""Disposable MariaDB tests for offline binding upgrades and manifest receipts."""

from __future__ import annotations

import hashlib
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from test_instances import (  # noqa: F401 - pytest discovers imported fixtures
    _seed_native_route_row,
    instance_hub,
    native_hub,
    native_mutation_hub,
    native_routes,
)

from palimpsest_hub.services.native_state_activation import _PROOFS
from palimpsest_hub.services.native_state_binding import bind_manifest, install_bind_manifest_routine, upgrade_binding
from palimpsest_hub.services.native_state_connection import NativeStateError
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_grants import NativeGrantBindingError
from palimpsest_hub.services.native_state_hold import OPERATOR_ROLE
from palimpsest_hub.services.native_state_import import _insert_receipt, _receipt_digest


def _profile(n):
    return n.h.settings.palimpsest_hub_native_profiles["approved"].model_dump(mode="json")


async def _binding(connection):
    return (
        await connection.execute(
            text(
                "SELECT environment_id,profile_alias,profile_digest,manifest_digest,image_id,receipt_digest,revision "
                "FROM palimpsest_native_bindings"
            )
        )
    ).one()


async def test_upgrade_binding_exact_qualification_and_replay(native_mutation_hub, native_private_tmp_path):  # noqa: F811
    n = native_mutation_hub
    profile = _profile(n)
    qualification = {
        "schema": "palimpsest.native-activation.v1",
        "installation_id": n.installation,
        "controllers": ["one", "three", "two"],
        "proofs": dict.fromkeys(_PROOFS, digest("proof")),
        "publication": {
            "kind": "manila-namespace-v1",
            "share_id": profile["share_id"],
            "export": profile["export"],
            "root": profile["publication_root"],
            "fs_name": profile["ceph_fs_name"],
            "data_pool": profile["ceph_data_pool"],
        },
        "profiles": {
            "approved": {
                "directory": str(native_private_tmp_path / "legacy"),
                "handoff_receipt_id": str(uuid4()),
                "profile": profile,
            }
        },
    }
    document = canonical_json(qualification)
    path = native_private_tmp_path / "qualification.json"
    path.touch(mode=0o600)
    path.write_bytes(document)
    expected = digest(qualification)
    profiles = {"approved": digest(profile)}
    evidence = {
        "installation_id": n.installation,
        "qualification_digest": expected,
        "environment_id": None,
        "profiles": profiles,
    }
    receipt_id = str(uuid4())
    receipt = _receipt_digest(n.installation, receipt_id, "activate", evidence)
    async with n.admin.begin() as conn:
        await _insert_receipt(conn, n.installation, receipt_id, "activate", evidence)
        await conn.execute(
            text("UPDATE palimpsest_native_state_schema SET activation_receipt=:receipt"), {"receipt": receipt}
        )
        await conn.execute(text("DROP TABLE palimpsest_native_bindings"))

    async def upgrade(reviewed=expected):
        async with n.admin.connect() as conn:
            return await upgrade_binding(conn, n.db.general, qualification_path=path, expected_digest=reviewed)

    with pytest.raises(NativeStateError, match="differs from the activation receipt"):
        await upgrade(digest("unreviewed"))
    path.write_bytes(document + b"\n")
    with pytest.raises(NativeStateError, match="differs from the exact reviewed bytes"):
        await upgrade()
    path.write_bytes(document)
    mismatched = evidence | {"profiles": {"approved": digest("different-profile")}}
    mismatched_id = str(uuid4())
    async with n.admin.begin() as conn:
        await _insert_receipt(conn, n.installation, mismatched_id, "activate", mismatched)
        await conn.execute(
            text("UPDATE palimpsest_native_state_schema SET activation_receipt=:receipt"),
            {"receipt": _receipt_digest(n.installation, mismatched_id, "activate", mismatched)},
        )
    with pytest.raises(NativeStateError, match="receipt conflicts"):
        await upgrade()
    async with n.admin.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_native_state_schema SET activation_receipt=:receipt"), {"receipt": receipt}
        )
    with pytest.raises(NativeStateError, match="selected grant to be suspended"):
        await upgrade()
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='suspended'"))
    async with n.admin.connect() as conn:
        assert not await conn.scalar(text("SHOW TABLES LIKE 'palimpsest_native_bindings'"))
    result = await upgrade()
    assert result == {"installation_id": n.installation, "profiles": profiles, "receipt_digest": receipt}
    assert await upgrade() == result
    async with n.api.connect() as conn:
        assert (
            await conn.execute(
                text(
                    "SELECT environment_id,profile_alias,profile_digest,manifest_digest FROM palimpsest_native_bindings"
                )
            )
        ).one() == (n.environment, "approved", digest(profile), profile["manifest_digest"])
        with pytest.raises(OperationalError):
            await conn.execute(text("SELECT revision FROM palimpsest_native_bindings"))
    async with n.admin.begin() as conn:
        expected_row = (n.environment, "approved", digest(profile), profile["manifest_digest"], None, receipt, 0)
        assert await _binding(conn) == expected_row
        await conn.execute(text("UPDATE palimpsest_native_bindings SET revision=1"))
    with pytest.raises(NativeStateError, match="existing native binding differs"):
        await upgrade()
    async with n.admin.connect() as conn:
        assert await _binding(conn) == expected_row[:-1] + (1,)


@pytest.fixture
async def manifest_binding(native_mutation_hub):  # noqa: F811 — pytest resolves the imported fixture by name
    n = native_mutation_hub
    n.new = _profile(n)
    n.old = n.new | {"manifest_digest": None}
    n.image = n.body["image_id"]
    async with n.admin.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_native_bindings SET profile_digest=:profile,manifest_digest=NULL"),
            {"profile": digest(n.old)},
        )
        await install_bind_manifest_routine(conn, n.db.general)
        for name in ("palimpsest_native_op_alice", "palimpsest_native_op_bob"):
            await conn.execute(text(f"GRANT {OPERATOR_ROLE} TO '{name}'@'%'"))
            await conn.execute(text(f"SET DEFAULT ROLE {OPERATOR_ROLE} FOR '{name}'@'%'"))
    n.alice = n.db.engine(n.db.native, "palimpsest_native_op_alice")
    n.bob = n.db.engine(n.db.native, "palimpsest_native_op_bob")
    return n


async def _bind(n, receipt=None, *, engine=None, **options):
    async with (engine or n.alice).connect() as conn:
        return await bind_manifest(
            conn,
            n.db.general,
            **(
                {
                    "environment_id": n.environment,
                    "image_id": n.image,
                    "receipt_id": receipt or str(uuid4()),
                    "profile_document": n.new,
                    "old_profile_document": n.old,
                }
                | options
            ),
        )


@pytest.mark.parametrize("visibility", ["public", "private", "internal"])
async def test_bind_manifest_identity_visibility_and_exact_replay(manifest_binding, visibility):
    n = manifest_binding
    creator = n.old["user_id"] if visibility == "private" else f"other-creator-{uuid4().hex}"
    async with n.general.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_hub_published_images SET visibility=:visibility,created_by=:creator"),
            {"visibility": visibility, "creator": creator},
        )
        storage = await conn.scalar(text("SELECT storage_binding_json FROM palimpsest_hub_published_images"))
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='revoked'"))
    receipt_id = str(uuid4())
    result = await _bind(n, receipt_id)
    assert result == {
        "image_id": n.image,
        "manifest_digest": n.new["manifest_digest"],
        "visibility": visibility,
        "project_id": n.old["project_id"],
        "created_by": creator,
        "storage_binding_sha256": hashlib.sha256(storage.encode()).hexdigest(),
        "old_profile_digest": digest(n.old),
        "new_profile_digest": digest(n.new),
        "receipt_id": receipt_id,
        "receipt_digest": result["receipt_digest"],
    }
    assert await _bind(n, receipt_id) == result
    with pytest.raises(NativeStateError, match="conflicts with the exact replay"):
        await _bind(n, receipt_id, engine=n.bob)
    with pytest.raises(NativeStateError, match="conflicts with the exact replay"):
        await _bind(n, receipt_id, image_id=str(uuid4()))
    async with n.admin.connect() as conn:
        assert await _binding(conn) == (
            n.environment,
            "approved",
            digest(n.new),
            n.new["manifest_digest"],
            n.image,
            result["receipt_digest"],
            1,
        )
        assert (
            await conn.scalar(text("SELECT actor FROM palimpsest_native_admin_receipts WHERE action='bind-manifest'"))
            == "palimpsest_native_op_alice"
        )
    async with n.alice.connect() as conn:
        with pytest.raises(OperationalError):
            await conn.execute(text("SELECT profile_digest FROM palimpsest_native_bindings"))
    with pytest.raises(NativeStateError, match="bind-manifest was refused"):
        await _bind(n, engine=n.api)


async def test_bind_manifest_refuses_undrained_selected_unreadable_and_profile_changes(manifest_binding):
    n = manifest_binding
    async with n.admin.connect() as conn:
        before = await _binding(conn)
    with pytest.raises(NativeGrantBindingError, match="selected grant is still open"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='suspended'"))
    with pytest.raises(NativeGrantBindingError, match="cleanup window is still open"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='eligible'"))
        await conn.execute(
            text(
                "UPDATE palimpsest_native_grants SET expires_us=CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 "
                "AS UNSIGNED)-1000000"
            )
        )
    with pytest.raises(NativeGrantBindingError, match="cleanup window is still open"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_grant_usage SET state='revoked'"))
        await conn.execute(text("UPDATE palimpsest_native_environments SET operation_id=:op"), {"op": str(uuid4())})
    with pytest.raises(NativeGrantBindingError, match="drained environment"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_environments SET operation_id=NULL"))
    row = await _seed_native_route_row(n)
    async with n.admin.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_native_instances SET environment_id=:env WHERE id=:id"),
            {"env": n.environment, "id": row.id},
        )
    with pytest.raises(NativeGrantBindingError, match="instance still owns work"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET status='error' WHERE id=:id"), {"id": row.id})
    with pytest.raises(NativeGrantBindingError, match="instance still owns work"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET server_id=NULL WHERE id=:id"), {"id": row.id})
    with pytest.raises(NativeGrantBindingError, match="lacks provider-absence evidence"):
        await _bind(n)
    async with n.admin.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_native_instances SET historical=1 WHERE id=:id"), {"id": row.id})
    async with n.general.begin() as conn:
        await conn.execute(
            text("UPDATE palimpsest_hub_published_images SET visibility='private',created_by=:foreign"),
            {"foreign": uuid4().hex},
        )
    with pytest.raises(NativeStateError, match="image is unreadable"):
        await _bind(n)
    async with n.general.begin() as conn:
        await conn.execute(text("UPDATE palimpsest_hub_published_images SET visibility='public'"))
    with pytest.raises(NativeStateError, match="image is unreadable"):
        await _bind(n, profile_document=n.new | {"manifest_digest": digest("different-manifest")})
    with pytest.raises(NativeStateError, match="change only the manifest digest"):
        await _bind(n, profile_document=n.new | {"user_id": uuid4().hex})
    with pytest.raises(NativeStateError, match="previous profile differs"):
        await _bind(n, old_profile_document=n.new)
    async with n.admin.connect() as conn:
        assert await _binding(conn) == before
        assert not await conn.scalar(
            text("SELECT 1 FROM palimpsest_native_admin_receipts WHERE action='bind-manifest'")
        )
