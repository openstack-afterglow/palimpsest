"""Deleting a directly published image: creator only, metadata only, and never while something refers to it."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
import test_public_images
from fastapi import HTTPException
from sqlalchemy import func, select
from test_image_source_closure import every_blob, oci_source, publish_source, stage_all
from test_public_images import ALICE, AMY, BOB, PROJECT_A, PROJECT_B, digest, human, publish

from palimpsest_hub.image_models import (
    PalimpsestHubImageJob,
    PalimpsestHubImageMembership,
    PalimpsestHubImageSourceBlob,
    PalimpsestHubLayerNode,
    PalimpsestHubPublishedImage,
)
from palimpsest_hub.instance_models import PalimpsestHubInstance
from palimpsest_hub.migration_models import ImageOrigin
from palimpsest_hub.models import PalimpsestHubLayer, RuntimeBlobReference
from palimpsest_hub.services import image_jobs as service

hub_images = test_public_images.hub_images
OWNER = human(ALICE, PROJECT_A)


def url(image):
    return "/v1/published-images/" + image["id"]


async def rows(h, image_id):
    async with h.factory() as session:

        async def count(model, column):
            return await session.scalar(select(func.count()).select_from(model).where(column == image_id))

        return {
            "image": await count(PalimpsestHubPublishedImage, PalimpsestHubPublishedImage.id),
            "origin": await count(ImageOrigin, ImageOrigin.image_id),
            "members": await count(PalimpsestHubImageMembership, PalimpsestHubImageMembership.image_id),
            "sources": await count(PalimpsestHubImageSourceBlob, PalimpsestHubImageSourceBlob.image_id),
            "references": await count(RuntimeBlobReference, RuntimeBlobReference.resource_id),
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["private", "internal", "public"])
async def test_creator_deletes_only_the_metadata_of_one_image(hub_images, visibility):
    h, payload = hub_images, b"hsqs-shared-by-two-images"
    kept = await publish(h, payload, OWNER, visibility=visibility, name="kept")
    dropped = await publish(h, payload, OWNER, visibility=visibility, name="dropped")
    survivor = await rows(h, kept["id"])

    response = await h.client.delete(url(dropped), headers=OWNER)
    assert response.status_code == 204, response.text

    assert set((await rows(h, dropped["id"])).values()) == {0}
    assert (await h.client.get(url(dropped), headers=OWNER)).status_code == 404
    assert (await h.client.delete(url(dropped), headers=OWNER)).status_code == 404
    listed = (await h.client.get("/v1/published-images", headers=OWNER)).json()["items"]
    assert [item["id"] for item in listed] == [kept["id"]]
    assert await rows(h, kept["id"]) == survivor
    async with h.factory() as session:
        assert await session.scalar(select(PalimpsestHubLayer).where(PalimpsestHubLayer.blob_digest == digest(payload)))
        assert await session.scalar(select(func.count()).select_from(PalimpsestHubLayerNode)) == 1
    assert h.store.exists(digest(payload))


@pytest.mark.asyncio
async def test_the_source_closure_rows_go_too_and_the_quota_is_free_again(hub_images):
    h, source = hub_images, oci_source("closure")
    await stage_all(h, every_blob(source), OWNER)
    published = await publish_source(h, source, OWNER)
    assert published.status_code == 201, published.text
    image = published.json()
    assert (await rows(h, image["id"]))["sources"] == len(source["items"])
    used = (await h.client.get("/v1/published-images/quota", headers=OWNER)).json()

    assert (await h.client.delete(url(image), headers=OWNER)).status_code == 204

    assert set((await rows(h, image["id"])).values()) == {0}
    assert (await h.client.get("/v1/published-images/quota", headers=OWNER)).json() != used
    assert all(h.store.exists(digest(blob)) for blob in every_blob(source))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("headers", "status"),
    [(human(AMY, PROJECT_A), 404), (human(BOB, PROJECT_B), 404), ({}, 401), ({"Authorization": "Bearer x"}, 401)],
)
async def test_nobody_else_deletes_a_public_image(hub_images, headers, status):
    image = await publish(hub_images, b"hsqs-not-yours", OWNER, visibility="public", name="public")
    assert (await hub_images.client.delete(url(image), headers=headers)).status_code == status
    assert (await rows(hub_images, image["id"]))["image"] == 1


@pytest.mark.asyncio
async def test_an_image_without_a_recorded_creator_is_nobodys(hub_images):
    image = await publish(hub_images, b"hsqs-legacy", OWNER, visibility="internal", name="legacy")
    async with hub_images.factory() as session:
        (await session.get(PalimpsestHubPublishedImage, image["id"])).created_by = None
        await session.commit()
    assert (await hub_images.client.delete(url(image), headers=OWNER)).status_code == 404
    assert (await rows(hub_images, image["id"]))["image"] == 1


@pytest.mark.asyncio
async def test_a_base_or_managed_image_is_refused(hub_images):
    h = hub_images
    base = await publish(h, b"hsqs-base", OWNER, visibility="private", name="base")
    child = await publish(h, b"hsqs-child", OWNER, visibility="private", name="child")
    async with h.factory() as session:
        origin = await session.get(ImageOrigin, child["id"])
        origin.kind, origin.base_id, origin.base_digest = "extension", base["id"], base["manifest_digest"]
        await session.commit()
    for image in (base, child):
        assert (await h.client.delete(url(image), headers=OWNER)).status_code == 409
        assert (await rows(h, image["id"]))["members"] == 1


@pytest.mark.asyncio
async def test_an_image_of_a_job_is_left_to_the_job(hub_images):
    image = await publish(hub_images, b"hsqs-job", OWNER, visibility="private", name="job")
    async with hub_images.factory() as session:
        session.add(
            PalimpsestHubImageJob(
                id=image["id"],
                project_id=PROJECT_A,
                created_by=ALICE,
                request_id=str(uuid4()),
                kind="registry",
                name="job",
                request_digest=digest(b"job"),
                request_json={},
                status="complete",
            )
        )
        await session.commit()
    response = await hub_images.client.delete(url(image), headers=OWNER)
    assert response.status_code == 409 and "image job" in response.json()["detail"]
    assert (await rows(hub_images, image["id"]))["image"] == 1


@pytest.mark.asyncio
async def test_an_image_named_by_an_instance_stays_until_the_instance_is_deleted(hub_images):
    h, instance = hub_images, str(uuid4())
    image = await publish(h, b"hsqs-in-use", OWNER, visibility="public", name="used")
    async with h.factory() as session:
        session.add(
            PalimpsestHubInstance(
                id=instance,
                project_id=PROJECT_B,  # Another project's instance counts as well.
                created_by=BOB,
                request_id=str(uuid4()),
                request_digest=digest(b"instance"),
                name="uses-image",
                spec_json={"published_image_id": image["id"]},
                status="ready",
                capability_expires_at=datetime.now(UTC),
            )
        )
        await session.commit()
    assert (await h.client.delete(url(image), headers=OWNER)).status_code == 409
    async with h.factory() as session:
        (await session.get(PalimpsestHubInstance, instance)).status = "deleted"
        await session.commit()
    assert (await h.client.delete(url(image), headers=OWNER)).status_code == 204


@pytest.mark.asyncio
async def test_authority_is_checked_again_under_the_lock(hub_images, monkeypatch):
    image = await publish(hub_images, b"hsqs-revoked", OWNER, visibility="private", name="revoked")

    async def revoked(_):
        raise HTTPException(status_code=403, detail="writer revoked")

    monkeypatch.setattr(service, "fresh_writer", revoked)
    assert (await hub_images.client.delete(url(image), headers=OWNER)).status_code == 403
    assert (await rows(hub_images, image["id"]))["image"] == 1
