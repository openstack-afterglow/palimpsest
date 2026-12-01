"""Authenticated assessment and immutable publication of ordered layer compositions."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from palimpsest_hub.api.hub import _factory_or_503, _store_or_503
from palimpsest_hub.api.image_jobs import bounded_json
from palimpsest_hub.api.published_images import _fresh_writer, image_graph_reader, image_writer
from palimpsest_hub.auth import get_package_member_info, package_target_project_id, validate_token
from palimpsest_hub.services import image_keys, layer_compositions
from palimpsest_hub.services.worker_leases import run_blocking

router = APIRouter()
_DIGEST = r"^sha256:[0-9a-f]{64}$"


class PublicationPin(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: UUID
    digest: str = Field(pattern=_DIGEST)


class LayerPin(PublicationPin):
    layer_digest: str = Field(pattern=_DIGEST)


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    base: PublicationPin
    layers: list[LayerPin] = Field(min_length=1, max_length=127)


class CreateRequest(CheckRequest):
    request_id: UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}$")
    report_digest: str = Field(pattern=_DIGEST)
    acknowledgement_digest: str | None = Field(default=None, pattern=_DIGEST)


def _authorize(actor, *, write=False):
    if package_target_project_id(actor) != actor["project_id"] or not layer_compositions.can_read(actor):
        raise HTTPException(403, "Image composition policy denied")
    if write:
        if actor.get("actor_type") == "image-key":
            allowed = "images:publish" in actor["image_actions"] and "images:composition_create" in actor.get(
                "composition_actions", ()
            )
        else:
            allowed = {"packages:write", "images:composition_create"} <= set(actor.get("package_actions", ()))
        if not allowed:
            raise HTTPException(403, "Image composition policy denied")
    return actor


async def _reader(actor: dict = Depends(image_graph_reader)):
    return _authorize(actor)


async def _writer(actor: dict = Depends(image_writer)):
    return _authorize(actor, write=True)


async def _recheck(actor, *, write=False):
    if write:
        current = await _fresh_writer(actor)
    elif actor.get("actor_type") == "image-key":
        current = await image_keys.fresh_actor(actor, "images:read")
    else:
        token = await run_blocking(validate_token, actor["token"], actor["project_id"])
        current = await get_package_member_info(token_info=token)
    if (current.get("user_id"), current.get("project_id")) != (actor["user_id"], actor["project_id"]):
        raise HTTPException(403, "Image composition subject changed")
    _authorize(current, write=write)


@router.post("/layer-compositions/check", operation_id="check_layer_composition")
async def check(request: Request, actor: dict = Depends(_reader)):
    body = await bounded_json(request, CheckRequest, 32768)
    return await layer_compositions.check(
        _factory_or_503(), _store_or_503(), actor, body.model_dump(mode="json"), recheck=lambda: _recheck(actor)
    )


@router.post("/layer-compositions", status_code=201, operation_id="create_layer_composition")
async def create(request: Request, actor: dict = Depends(_writer)):
    body = await bounded_json(request, CreateRequest, 32768)
    return await layer_compositions.create(
        _factory_or_503(),
        _store_or_503(),
        actor,
        body.model_dump(mode="json"),
        recheck=lambda: _recheck(actor, write=True),
    )
