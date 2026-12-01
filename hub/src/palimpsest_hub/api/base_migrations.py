"""Authenticated structural checks and publication of sealed base migrations."""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from palimpsest_hub.api.hub import _factory_or_503, _store_or_503
from palimpsest_hub.api.image_jobs import bounded_json
from palimpsest_hub.api.published_images import _fresh_writer, image_graph_reader, image_writer
from palimpsest_hub.auth import get_package_member_info, package_target_project_id, validate_token
from palimpsest_hub.services import base_migrations, image_keys
from palimpsest_hub.services.worker_leases import run_blocking

router = APIRouter()
_DIGEST = r"^sha256:[0-9a-f]{64}$"


class CheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    existing_image_id: UUID
    existing_image_manifest_digest: str = Field(pattern=_DIGEST)
    old_base_id: UUID
    old_base_manifest_digest: str = Field(pattern=_DIGEST)
    new_base_id: UUID
    new_base_manifest_digest: str = Field(pattern=_DIGEST)


class RegisterRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}$")
    visibility: Literal["private", "internal", "public"] = "private"
    report_digest: str = Field(pattern=_DIGEST)
    acknowledge_compatibility_risk: bool = Field(default=False, strict=True)


def _authorize(actor, *, write=False):
    if package_target_project_id(actor) != actor["project_id"]:
        raise HTTPException(403, "Migration requires the exact authenticated project")
    if actor.get("actor_type") == "image-key":
        required = {"images:read", "images:publish"} if write else {"images:read"}
        allowed = actor.get("image_actions", ())
        actions = actor.get("migration_actions", ())
    else:
        required = {"packages:inventory", "packages:read"}
        if write:
            required.add("packages:write")
        actions = allowed = actor.get("package_actions", ())
    policy = {"images:migration_read", "images:migration_register"} if write else {"images:migration_read"}
    if not required <= set(allowed) or not policy <= set(actions):
        raise HTTPException(403, "Image migration policy denied")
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
        raise HTTPException(403, "Image migration subject changed")
    return _authorize(current, write=write)


@router.post("/base-migrations/check", operation_id="check_base_migration")
async def check(request: Request, actor: dict = Depends(_reader)):
    body = await bounded_json(request, CheckRequest, 4096, invalid_detail="invalid base migration check request")
    return await base_migrations.check(
        _factory_or_503(), _store_or_503(), actor, body.model_dump(mode="json"), recheck=lambda: _recheck(actor)
    )


@router.get("/base-migrations/{check_id}", operation_id="get_base_migration_report")
async def get_report(check_id: UUID, actor: dict = Depends(_reader)):
    return await base_migrations.get_report(_factory_or_503(), actor, str(check_id))


@router.post("/base-migrations/{check_id}/register", status_code=201, operation_id="register_base_migration")
async def register(check_id: UUID, request: Request, actor: dict = Depends(_writer)):
    body = await bounded_json(
        request,
        RegisterRequest,
        4096,
        invalid_detail="invalid base migration registration request; generic confirmation fields are not accepted",
    )
    return await base_migrations.register(
        _factory_or_503(),
        _store_or_503(),
        actor,
        str(check_id),
        body.model_dump(mode="json"),
        recheck=lambda: _recheck(actor, write=True),
    )
