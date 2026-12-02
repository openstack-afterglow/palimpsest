"""Migration product tests: real SQL and pinned stored bytes, no cloud or remote effects."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from palimpsest_local import base_migration as structure
from palimpsest_local.image_manifest import manifest_digest, normalize_manifest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from test_image_jobs import HUMAN, digest, publication_manifest, publish_manifest, upload_publication_payload
from test_image_jobs import images as images_fixture  # noqa: F401 — imported pytest fixture
from test_migration_squashfs import _Image, bad_xattr_index_image

from palimpsest_hub.api import base_migrations as api
from palimpsest_hub.api import hub as hub_api
from palimpsest_hub.api import published_images as publication_api
from palimpsest_hub.image_models import PalimpsestHubPublicationPayload, PalimpsestHubPublishedImage
from palimpsest_hub.migration_models import (
    ImageOrigin,
    MigrationAudit,
    MigrationCheck,
    MigrationInspection,
    MigrationRecord,
)
from palimpsest_hub.models import PalimpsestHubLayer
from palimpsest_hub.services import base_migrations as service
from palimpsest_hub.services import (
    image_quota,
    inspection_slots,
    migration_inspection,
    migration_payloads,
    migration_squashfs,
)
from palimpsest_hub.services import published_images as publications
from palimpsest_hub.services.hub_store import get_blob_store

ACTIONS = {
    "packages:read",
    "packages:inventory",
    "packages:write",
    "images:migration_read",
    "images:migration_register",
}
ACTOR = {"project_id": "alpha", "user_id": "caller", "package_actions": ACTIONS}


@pytest.fixture
async def migration(images_fixture, monkeypatch):  # noqa: F811 — pytest resolves the imported fixture by name
    images = images_fixture
    app = images.client._transport.app
    app.include_router(api.router, prefix="/v1")
    original = app.dependency_overrides[publication_api.image_graph_reader]

    async def identify(request: api.Request):
        actor = await original(request)
        actor["package_actions"] = ACTIONS - set(request.headers.get("X-Remove-Action", "").split(","))
        if request.headers.get("X-Key"):
            actor.update(
                actor_type="image-key",
                key_id="a" * 32,
                image_actions={"images:publish"}
                if request.headers["X-Key"] == "publish-only"
                else {"images:read", "images:publish"},
                migration_actions=ACTIONS,
            )
        return actor

    async def recheck(actor, *, write=False):
        return api._authorize(actor, write=write)

    app.dependency_overrides[publication_api.image_graph_reader] = identify
    app.dependency_overrides[publication_api.image_writer] = identify
    monkeypatch.setattr(api, "_recheck", recheck)
    images.settings.palimpsest_hub_migration_max_input_bytes = 1024**2
    monkeypatch.setattr(service, "get_settings", lambda: images.settings)
    async with images.factory() as session:
        await image_quota.assign_tier(session, "user", "caller", "paid", "test-admin")
        await image_quota.assign_tier(session, "project", "alpha", "paid", "test-admin")
        await session.commit()
    return images


def layer(path, value, *, leaf=b"status", root_mode=0o755):
    machine = _Image(path)
    dpkg = machine.directory([(leaf, machine.file(value))])
    lib = machine.directory([(b"dpkg", dpkg)])
    var = machine.directory([(b"lib", lib)])
    root, _, _ = machine.directory([(b"var", var)], mode=root_mode)
    return machine.finish(root).read_bytes()


async def publish(h, name, *payloads, version="22.04", visibility="private", source=None):
    for payload in payloads:
        assert (await upload_publication_payload(h, payload)).status_code == 200
    manifest = publication_manifest(*payloads)
    for item in manifest["layers"]:
        item.pop("id")
        item.pop("parent_id")
    manifest.update(os_family="ubuntu", os_version=version)
    if source is not None:
        manifest["source"] = source
    reply = await publish_manifest(h, manifest, name=name, visibility=visibility)
    assert reply.status_code == 201, reply.text
    return reply.json()


async def candidates(h, tmp_path, *, conflict=False, release="22.04", root_mode=0o755, visibility="private"):
    a = layer(tmp_path / "old", b"base")
    b = layer(tmp_path / "kept", b"application", root_mode=root_mode)
    c = layer(tmp_path / "new", b"changed", leaf=b"status" if conflict else b"other")
    return (
        await publish(h, "existing", a, b, visibility=visibility),
        await publish(h, "old", a, visibility=visibility),
        await publish(h, "new", c, version=release, visibility=visibility),
    ), (a, b, c)


def pins(images):
    return {
        key: value
        for role, image in zip(("existing_image", "old_base", "new_base"), images, strict=True)
        for key, value in ((role + "_id", image["id"]), (role + "_manifest_digest", image["manifest_digest"]))
    }


async def check(h, inputs, headers=HUMAN):
    return await h.client.post("/v1/base-migrations/check", json=pins(inputs), headers=headers)


async def register(h, report, headers=HUMAN, **overrides):
    return await h.client.post(
        f"/v1/base-migrations/{report['id']}/register",
        headers=headers,
        json={"request_id": str(uuid4()), "name": "combined", "report_digest": report["report_digest"], **overrides},
    )


@pytest.mark.parametrize("release", ["22.04", "24.04"])
async def test_exact_stored_check_register_and_original_reuse(migration, tmp_path, release, monkeypatch):
    inputs, contents = await candidates(migration, tmp_path, release=release, visibility="internal")
    current, old, new = inputs
    original_detail = await migration.client.get(f"/v1/published-images/{current['id']}", headers=HUMAN)
    assert original_detail.status_code == 200
    checked = await check(migration, inputs)
    assert checked.status_code == 200, checked.text
    value = checked.json()
    assert value["report"]["verdict"] == value["effective_verdict"] == "clean"
    assert value["report"]["inputs_complete"] is True
    assert value["report"]["os_release_changed"] is (release != "22.04")
    assert value["report"]["statement"] == structure.STATEMENT
    assert structure.report_digest(value["report"]) == value["report_digest"]

    def no_reinspection(*_):
        pytest.fail("cached check or registration reran inspection")

    monkeypatch.setattr(service.migration_inspection, "inspect_payloads", no_reinspection)
    assert (await check(migration, inputs)).json()["id"] == value["id"]
    request_id = str(uuid4())
    registered = await register(migration, value, request_id=request_id)
    assert registered.status_code == 201, registered.text
    result = registered.json()
    assert result["id"] not in {current["id"], old["id"], new["id"]}
    assert result["migration"]["original_image_id"] == current["id"]
    assert result["migration"]["original_image_manifest_digest"] == current["manifest_digest"]
    assert result["migration"]["package_state_conflict"] == 0
    assert result["migration"]["statement"] == structure.STATEMENT
    assert result["manifest"]["os_version"] == release
    assert [item["digest"] for item in result["nodes"]] == [digest(contents[2]), digest(contents[1])]
    assert result["nodes"][1]["parent_id"] == result["nodes"][0]["id"]
    assert result["nodes"][1]["id"] != current["nodes"][1]["id"]
    exact, original = [
        await publications.resolve_image(migration.factory, item["id"], ACTOR) for item in (result, current)
    ]
    assert exact["manifest"]["runtime"] == original["manifest"]["runtime"]
    assert exact["source_closure"] == []
    reread = await migration.client.get(f"/v1/published-images/{current['id']}", headers=HUMAN)
    assert reread.json() == original_detail.json()
    blob = await migration.client.get(
        f"/v1/published-images/{current['id']}/blobs/{digest(contents[0])}", headers=HUMAN
    )
    assert blob.content == contents[0]
    async with migration.factory() as session:
        assert (
            await service.admit_launch(
                session, migration.store, ACTOR, original, {"request_id": str(uuid4())}, action="start"
            )
            is None
        )
        preview = await session.get(MigrationCheck, value["id"])
        preview.expires_at = inspection_slots.now() - timedelta(seconds=1)
        await session.commit()
    assert (await register(migration, value, request_id=request_id)).json() == result
    assert (
        await register(migration, value, request_id=request_id, acknowledge_compatibility_risk=True)
    ).status_code == 409
    assert (await register(migration, value)).status_code == 404
    archived = await migration.client.get(f"/v1/base-migrations/{value['id']}", headers=HUMAN)
    assert archived.json() == value
    foreign = {**HUMAN, "X-User": "other"}
    for image in inputs:
        assert (await migration.client.get(f"/v1/published-images/{image['id']}", headers=foreign)).status_code == 200
    assert (await migration.client.get(f"/v1/base-migrations/{value['id']}", headers=foreign)).status_code == 404
    other_key = await migration.client.get(f"/v1/base-migrations/{value['id']}", headers={**HUMAN, "X-Key": "read"})
    assert other_key.status_code == 404
    async with migration.factory() as session:
        assert await session.scalar(select(func.count()).select_from(MigrationAudit)) == 1


async def test_exact_registration_replays_skip_rate_limits_but_first_requests_do_not(migration, tmp_path, monkeypatch):
    inputs, _ = await candidates(migration, tmp_path)
    value = (await check(migration, inputs)).json()
    request_id = str(uuid4())
    first = await register(migration, value, request_id=request_id)
    assert first.status_code == 201, first.text
    async with migration.factory() as session:
        attempts = await session.scalar(select(func.count()).select_from(MigrationInspection))

    def no_reservation(*args, **kwargs):
        pytest.fail("exact replay reserved an inspection slot")

    with monkeypatch.context() as replaying:
        replaying.setattr(inspection_slots, "reserve", no_reservation)
        for _ in range(8):
            replay = await register(migration, value, request_id=request_id)
            assert replay.status_code == 201 and replay.json() == first.json()
        changed = await register(migration, value, request_id=request_id, name="renamed")
        assert changed.status_code == 409
        foreign = await register(migration, value, {**HUMAN, "X-User": "other"}, request_id=request_id)
        assert foreign.status_code == 409
    async with migration.factory() as session:
        assert await session.scalar(select(func.count()).select_from(MigrationInspection)) == attempts
    monkeypatch.setattr(inspection_slots, "_LIMITS", ((120, 4), (12, 2), (1, 1)))
    limited = await register(migration, value)
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "5"


@pytest.mark.parametrize("incomplete", [False, True])
async def test_nonclean_needs_fresh_dedicated_intent_and_denies_extension(migration, tmp_path, incomplete, monkeypatch):
    inputs, _ = await candidates(migration, tmp_path, conflict=True)
    if incomplete:
        actual = migration_inspection._run
        monkeypatch.setattr(migration_inspection, "_run", lambda *args: actual(*args) if args[2] == "root" else None)
    checked = await check(migration, inputs)
    assert checked.status_code == 200, checked.text
    value = checked.json()
    assert value["effective_verdict"] == ("incomplete" if incomplete else "conflict")
    assert value["report"]["counts"]["package_state_conflict"] == (0 if incomplete else 1)
    assert bool(value["report"]["coverage"]) is incomplete

    def no_payload_work(*args, **kwargs):
        pytest.fail("unacknowledged registration attempted payload work")

    with monkeypatch.context() as denied:
        denied.setattr(service, "verify_payloads", no_payload_work)
        denied.setattr(hub_api, "_locked_blobs", no_payload_work)
        assert (await register(migration, value)).json()["detail"]["reason"] == "acknowledgement-required"
    for field in ("force", "yes", "confirm", "recreate"):
        refusal = await register(migration, value, **{field: True})
        assert refusal.status_code == 422
        assert refusal.json()["detail"] == (
            "invalid base migration registration request; generic confirmation fields are not accepted"
        )
    refusal = await register(migration, value, acknowledge_compatibility_risk="true")
    assert refusal.status_code == 422
    assert refusal.json()["detail"].startswith("invalid base migration registration request")
    approved = await register(migration, value, acknowledge_compatibility_risk=True)
    assert approved.status_code == 201, approved.text
    image = approved.json()
    extension = await migration.client.post(
        "/v1/published-images/extensions",
        headers=HUMAN,
        json={
            "request_id": str(uuid4()),
            "name": "extension",
            "base_image_id": image["id"],
            "layers": [{"digest": image["nodes"][-1]["digest"], "size_bytes": image["nodes"][-1]["size_bytes"]}],
        },
    )
    assert extension.status_code == 409 and "cannot be extended" in extension.text
    selected = await publications.resolve_image(migration.factory, image["id"], ACTOR)
    prepared = await service.prepare_launch(migration.factory, migration.store, ACTOR, selected)
    async with migration.factory() as session:
        for action in ("start", "resume"):
            operation = {"request_id": str(uuid4()), "report_digest": value["report_digest"]}
            target = str(uuid4())
            with pytest.raises(HTTPException, match="acknowledgement-required"):
                await service.admit_launch(
                    session,
                    migration.store,
                    ACTOR,
                    selected,
                    operation,
                    action=action,
                    instance_id=target,
                    prepared=prepared,
                )
            operation["acknowledge_compatibility_risk"] = True
            with pytest.raises(HTTPException, match="automatic-restart-forbidden"):
                await service.admit_launch(
                    session,
                    migration.store,
                    ACTOR,
                    selected,
                    {**operation, "restart_policy": "unless-stopped"},
                    action=action,
                    instance_id=target,
                    prepared=prepared,
                )
            decision = await service.admit_launch(
                session,
                migration.store,
                ACTOR,
                selected,
                operation,
                action=action,
                instance_id=target,
                prepared=prepared,
            )
            assert decision.restart_policy == "no"
        await session.commit()
        rows = (await session.scalars(select(MigrationAudit))).all()
        assert {row.action for row in rows} == {"create-combination", "start", "resume"}
        assert all(row.actor == "caller" and row.reason == "risk-acknowledged" for row in rows)


async def test_stale_forged_inaccessible_unsupported_and_corrupt_are_not_risks(migration, tmp_path):
    inputs, contents = await candidates(migration, tmp_path, conflict=True)
    checked = await check(migration, inputs)
    value = checked.json()
    assert checked.status_code == 200, checked.text
    foreign = {**HUMAN, "X-User": "other"}
    assert (await check(migration, inputs, foreign)).status_code == 404
    assert (await check(migration, inputs, {**HUMAN, "X-Remove-Action": "images:migration_read"})).status_code == 403
    assert (await register(migration, value, {**HUMAN, "X-Key": "publish-only"})).status_code == 403
    assert (await register(migration, value, foreign, acknowledge_compatibility_risk=True)).status_code == 404
    assert (
        await register(migration, value, report_digest="sha256:" + "a" * 64, acknowledge_compatibility_risk=True)
    ).status_code == 409
    bad_os = await publish(migration, "unsupported", contents[2], version="26.04")
    assert (await check(migration, (*inputs[:2], bad_os))).json()["detail"]["reason"] == "unsupported-release-step"
    same = await publish(migration, "same-base", contents[0], source={"kind": "local", "reference": "test-alias"})
    assert (await check(migration, (*inputs[:2], same))).json()["detail"]["reason"] == "same-base-payloads"
    forged = publication_manifest(contents[0])
    forged["source"] = {"kind": "local", "metadata": {"migration": {"effective_risk_verdict": "clean"}}}
    assert (await publish_manifest(migration, forged)).status_code == 422
    migration.store.blob_path(digest(contents[2])).write_bytes(b"!" * len(contents[2]))
    refusal = await register(migration, value, acknowledge_compatibility_risk=True)
    assert refusal.status_code == 409 and "payload unavailable or changed" in refusal.text
    async with migration.factory() as session:
        assert await session.scalar(select(func.count()).select_from(MigrationRecord)) == 0


@pytest.mark.parametrize("position", range(3))
async def test_managed_devcontainer_cannot_be_a_migration_input(migration, tmp_path, monkeypatch, position):
    inputs, _ = await candidates(migration, tmp_path)
    preview = await check(migration, inputs)
    assert preview.status_code == 200, preview.text
    identity = inputs[position]["id"]
    async with migration.factory() as session:
        (await session.get(ImageOrigin, identity)).kind = "devcontainer"
        await session.commit()

    listed = await migration.client.get(f"/v1/published-images/{identity}", headers=HUMAN)
    assert listed.status_code == 200, listed.text

    def no_payload_work(*args, **kwargs):
        pytest.fail("managed migration input reached payload work")

    monkeypatch.setattr(service, "_assess", no_payload_work)
    monkeypatch.setattr(service, "verify_payloads", no_payload_work)
    for denied in (await check(migration, inputs), await register(migration, preview.json())):
        assert denied.status_code == 409
        assert denied.json()["detail"] == {"reason": "managed-publication-input"}
    async with migration.factory() as session:
        assert await session.scalar(select(func.count()).select_from(MigrationRecord)) == 0


@pytest.mark.parametrize("legacy_physical", [False, True])
async def test_managed_only_membership_does_not_authorize_payload_reuse(migration, tmp_path, legacy_physical):
    payload = layer(tmp_path / "managed", b"managed")
    image = await publish(migration, "managed", payload)
    async with migration.factory() as session:
        (await session.get(ImageOrigin, image["id"])).kind = "devcontainer"
        stage = await session.get(PalimpsestHubPublicationPayload, ("alpha", "caller", digest(payload)))
        await session.delete(stage)
        if legacy_physical:
            physical = await session.scalar(
                select(PalimpsestHubLayer).where(PalimpsestHubLayer.blob_digest == digest(payload))
            )
            physical.kind = "squashfs"
        await session.commit()
        row = await session.get(PalimpsestHubPublishedImage, image["id"])
        assert await publications.image_reuse_policies(session, row, ACTOR, "internal") is None

    denied = await publish_manifest(migration, publication_manifest(payload), visibility="internal")
    assert denied.status_code == 404, denied.text
    assert denied.json()["detail"] == "publication payload not found"
    assert (await upload_publication_payload(migration, payload)).status_code == 200
    independent = await publish_manifest(migration, publication_manifest(payload), visibility="internal")
    assert independent.status_code == 201, independent.text


async def test_invalid_squashfs_index_is_a_hard_root_refusal(migration, tmp_path):
    inputs, _ = await candidates(migration, tmp_path)
    invalid = await publish(migration, "invalid-index", bad_xattr_index_image())
    response = await check(migration, (*inputs[:2], invalid))
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == "Invalid stored SquashFS structure or root metadata"


@pytest.mark.parametrize("version", ["v1", "v2", "v3"])
async def test_reader_revision_requires_fresh_preview_but_preserves_registered_report(
    migration, tmp_path, monkeypatch, version
):
    inputs, _ = await candidates(migration, tmp_path)
    with monkeypatch.context() as legacy:
        legacy.setattr(migration_inspection, "READER_VERSION", f"palimpsest.squashfs-layer-listing.{version}:worker-v1")
        previous = await check(migration, inputs)
        assert previous.status_code == 200, previous.text
        previous = previous.json()
        published = await register(migration, previous)
        assert published.status_code == 201, published.text

    url = f"/v1/base-migrations/{previous['id']}"
    assert (await migration.client.get(url, headers=HUMAN)).json() == previous
    assert (await register(migration, previous)).status_code == 409
    current = await check(migration, inputs)
    assert current.status_code == 200, current.text
    assert current.json()["id"] != previous["id"]


async def test_root_admission_and_unclassified_managed_record_fail_closed(migration, tmp_path):
    inputs, _ = await candidates(migration, tmp_path, root_mode=0o700)
    refused = await check(migration, inputs)
    assert refused.status_code == 422, refused.text
    inputs, _ = await candidates(migration, tmp_path)
    report = (await check(migration, inputs)).json()
    published = (await register(migration, report)).json()
    async with migration.factory() as session:
        await session.delete(await session.get(ImageOrigin, published["id"]))
        await session.commit()
    assert (await migration.client.get(f"/v1/published-images/{published['id']}", headers=HUMAN)).status_code == 409


async def test_cutover_classified_legacy_marker_is_inert(migration, tmp_path):
    payload = layer(tmp_path / "legacy", b"content")
    value = await publish(migration, "legacy", payload)
    async with migration.factory() as session:
        row = await session.get(PalimpsestHubPublishedImage, value["id"])
        row.manifest_json = normalize_manifest(
            {**row.manifest_json, "source": {"kind": "local", "metadata": {"migration": {"forged": True}}}}
        )
        row.manifest_digest = manifest_digest(row.manifest_json)
        origin = await session.get(ImageOrigin, row.id)
        origin.kind, origin.manifest_digest = "legacy", row.manifest_digest
        legacy_request, legacy_manifest = row.request_id, row.manifest_json
        await session.commit()
    exact = await publications.resolve_image(migration.factory, value["id"], ACTOR)
    assert "migration" not in exact
    replay = await publish_manifest(migration, legacy_manifest, request_id=legacy_request, name="legacy")
    assert replay.status_code == 201 and replay.json()["id"] == value["id"]
    assert (await publish_manifest(migration, legacy_manifest)).status_code == 422
    async with migration.factory() as session:
        assert (
            await service.admit_launch(
                session, migration.store, ACTOR, exact, {"request_id": str(uuid4())}, action="start"
            )
            is None
        )


async def test_remigration_inherits_risk_and_requires_exact_base(migration, tmp_path):
    inputs, contents = await candidates(migration, tmp_path, conflict=True)
    first = (await check(migration, inputs)).json()
    registered = await register(migration, first, acknowledge_compatibility_risk=True)
    assert registered.status_code == 201, registered.text
    result = registered.json()
    same = await publish(
        migration, "republished-base", contents[2], source={"kind": "local", "reference": "different-pin"}
    )
    replacement = await publish(migration, "second-base", layer(tmp_path / "next", b"value", leaf=b"absent"))
    assert (await check(migration, (result, same, replacement))).status_code == 422
    checked = await check(migration, (result, inputs[2], replacement))
    assert checked.status_code == 200, checked.text
    report = checked.json()
    assert report["report"]["verdict"] == "clean"
    assert report["report"]["requires_risk_acknowledgement"] is False
    assert report["effective_verdict"] == "conflict"
    assert report["report"]["inherited_risks"] == [
        {
            "role": "existing_image",
            "publication_id": result["id"],
            "manifest_digest": result["manifest_digest"],
            "report_digest": first["report_digest"],
            "verdict": "conflict",
        }
    ]
    assert (await register(migration, report, name="second-result")).status_code == 409
    approved = await register(migration, report, name="second-result", acknowledge_compatibility_risk=True)
    assert approved.status_code == 201
    assert approved.json()["migration"]["verdict"] == "conflict"


async def test_acknowledgement_cannot_bypass_quota_or_inspection_rate(migration, tmp_path, monkeypatch):
    inputs, _ = await candidates(migration, tmp_path, conflict=True)
    report = (await check(migration, inputs)).json()
    async with migration.factory() as session:
        await image_quota.assign_tier(session, "user", "caller", "free", "test-admin")
        await session.commit()
    refusal = await register(migration, report, acknowledge_compatibility_risk=True)
    assert refusal.status_code == 403
    assert refusal.json()["detail"]["code"] == "image_count_limit"
    monkeypatch.setattr(inspection_slots, "_LIMITS", ((1, 4), (1, 2), (1, 1)))
    response = await check(migration, inputs)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "5"
    response = await register(migration, report, acknowledge_compatibility_risk=True)
    assert response.status_code == 429
    assert response.headers["retry-after"] == "5"


@pytest.mark.parametrize(
    "occupied",
    [
        (("alpha", "caller"),),
        (("alpha", "alice"), ("alpha", "bob")),
        (("beta", "alice"), ("beta", "bob"), ("gamma", "carol"), ("gamma", "dave")),
    ],
)
async def test_inspection_slots_refuse_before_graph_fanout(migration, monkeypatch, occupied):
    async def no_db_fanout(*args):
        pytest.fail("unadmitted migration check resolved its input graph")

    monkeypatch.setattr(service, "_resolve_inputs", no_db_fanout)
    missing = [{"id": str(uuid4()), "manifest_digest": "sha256:" + "0" * 64}] * 3
    async with AsyncExitStack() as stack:
        for project, owner in occupied:
            await stack.enter_async_context(
                inspection_slots.reserve(
                    migration.factory, {"project_id": project, "user_id": owner}, "composition-create"
                )
            )
        response = await check(migration, missing)
        assert response.status_code == 429
        assert response.headers["retry-after"] == "5"
        response = await register(migration, {"id": str(uuid4()), "report_digest": missing[0]["manifest_digest"]})
        assert response.status_code == 429
        assert response.headers["retry-after"] == "5"


@pytest.mark.parametrize("point", ["commit", "fence-exit", "release"])
async def test_cancelled_inspection_releases_the_committed_slot(migration, monkeypatch, point):
    paused = asyncio.Event()
    resume = asyncio.Event()
    entered = False
    real_fence = inspection_slots.fence
    real_commit = AsyncSession.commit
    real_get = AsyncSession.get

    async def pause_commit(session):
        if any(isinstance(row, MigrationInspection) for row in session.new):
            paused.set()
            await resume.wait()
        await real_commit(session)

    @asynccontextmanager
    async def pause_fence_exit(factory):
        async with real_fence(factory) as session:
            yield session
        paused.set()
        await resume.wait()

    async def pause_release_get(session, entity, *args, **kwargs):
        if entity is MigrationInspection and not paused.is_set():
            paused.set()
            await resume.wait()
        return await real_get(session, entity, *args, **kwargs)

    async def reserve_once():
        nonlocal entered
        async with inspection_slots.reserve(migration.factory, ACTOR, "composition-check"):
            entered = True

    with monkeypatch.context() as patch:
        if point == "commit":
            patch.setattr(AsyncSession, "commit", pause_commit)
        elif point == "fence-exit":
            patch.setattr(inspection_slots, "fence", pause_fence_exit)
        else:
            patch.setattr(AsyncSession, "get", pause_release_get)
        task = asyncio.create_task(reserve_once())
        try:
            await asyncio.wait_for(paused.wait(), timeout=3)
            task.cancel()
            if point == "release":
                await asyncio.sleep(0)
                task.cancel()
        finally:
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=3)

    assert entered is (point == "release")
    async with migration.factory() as session:
        row = (await session.scalars(select(MigrationInspection))).one()
        assert row.active_until is None  # Release the slot, but retain the rate attempt.
    async with inspection_slots.reserve(migration.factory, ACTOR, "migration-register"):
        pass


@pytest.mark.parametrize("partial", ["old_base", "kept", "base-xattrs"])
def test_missing_topology_cannot_fabricate_findings(tmp_path, monkeypatch, partial):
    root = (0o755, 0, 0, structure.report_digest({}))
    specs = {
        role: [{"id": role, "digest": "sha256:" + digit * 64}]
        for role, digit in (("old_base", "1"), ("new_base", "2"), ("kept", "3"))
    }
    new = structure.Entry("etc", "dir", xattrs=root[3])
    kept = structure.Entry("etc", "file", xattrs=root[3], content=digest(b""))
    by_digest = {
        "1": migration_squashfs.LayerListing((), root, partial != "old_base", True),
        "2": migration_squashfs.LayerListing(
            (structure.Entry("etc", "dir"),) if partial == "base-xattrs" else (new,),
            root,
            True,
            partial != "base-xattrs",
        ),
        "3": migration_squashfs.LayerListing((kept,), root, partial != "kept", True),
    }
    monkeypatch.setattr(migration_inspection, "inspect_layer", lambda path: by_digest[path.name[0]])
    result = migration_inspection._worker(tmp_path, "entries", specs)
    assert result["report"]["verdict"] == "incomplete"
    assert result["report"]["findings"] == []
    assert result["report"]["layers"] == [{"index": 0, "id": "kept", "entries": 0}]
    assert result["coverage"]


@pytest.mark.parametrize("changed", [None, "payload", "storage"])
async def test_payload_hash_is_not_repeated_at_launch_admission(migration, tmp_path, monkeypatch, changed):
    inputs, contents = await candidates(migration, tmp_path)
    report = (await check(migration, inputs)).json()
    registered = await register(migration, report)
    assert registered.status_code == 201, registered.text
    selected = await publications.resolve_image(migration.factory, registered.json()["id"], ACTOR)
    prepared = await service.prepare_launch(migration.factory, migration.store, ACTOR, selected)
    assert set(prepared.stamps) == {digest(contents[1]), digest(contents[2])}

    def no_hash(*_args, **_kwargs):
        pytest.fail("payload was hashed during final admission")

    monkeypatch.setattr(migration_payloads, "_verify", no_hash)
    if changed == "payload":
        # Replace with the same bytes and size: only the storage identity moved.
        original = migration.store.blob_path(digest(contents[2]))
        replacement = original.with_name("test-replacement")
        replacement.write_bytes(contents[2])
        replacement.replace(original)
    elif changed == "storage":
        async with migration.factory() as session:
            row = await session.get(PalimpsestHubPublishedImage, selected["id"])
            row.storage_binding_json = {"kind": "local", "root": "moved"}
            await session.commit()
    async with migration.factory() as session:
        request = {"request_id": str(uuid4()), "report_digest": report["report_digest"]}
        if changed:
            message = "payload unavailable or changed" if changed == "payload" else "binding is stale or invalid"
            with pytest.raises(HTTPException, match=message):
                await service.admit_launch(
                    session, migration.store, ACTOR, selected, request, action="start", prepared=prepared
                )
            assert await session.scalar(select(func.count()).select_from(MigrationAudit)) == 1
        else:
            decision = await service.admit_launch(
                session, migration.store, ACTOR, selected, request, action="start", prepared=prepared
            )
            assert decision.effective_risk == "clean"


@pytest.mark.parametrize("internal_alias", ["directory", "file"])
async def test_configured_cas_root_alias_supports_publication_and_migration(
    migration, tmp_path, monkeypatch, internal_alias
):
    actual = tmp_path / "actual"
    actual.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(actual, target_is_directory=True)
    migration.settings.palimpsest_hub_local_path = str(alias / "cas")
    monkeypatch.setattr(hub_api, "get_blob_store", lambda: get_blob_store(migration.settings))
    inputs, contents = await candidates(migration, tmp_path)
    checked = await check(migration, inputs)
    assert checked.status_code == 200 and checked.json()["effective_verdict"] == "clean"
    approved = await register(migration, checked.json())
    assert approved.status_code == 201, approved.text

    # A configured ancestor alias is allowed; an alias below the store root is not.
    payloads = actual / "cas" / "blobs" / "sha256"
    original = payloads if internal_alias == "directory" else payloads / digest(contents[0])[7:]
    elsewhere = tmp_path / "elsewhere"
    original.rename(elsewhere)
    original.symlink_to(elsewhere, target_is_directory=internal_alias == "directory")
    replacement = await publish_manifest(migration, publication_manifest(contents[0]), name="after-symlink")
    assert replacement.status_code == 409, replacement.text
    denied = await register(migration, checked.json(), name="after-symlink")
    assert denied.status_code == 409, denied.text
