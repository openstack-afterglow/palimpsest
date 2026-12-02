"""Human-scoped GitHub connection and repository links; no Git transport proxy."""

from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from palimpsest_hub.api.hub import _legacy_writer
from palimpsest_hub.api.image_jobs import bounded_json, request_body
from palimpsest_hub.rate_limit import limiter
from palimpsest_hub.services import git_links
from palimpsest_hub.services.git_credentials import CredentialConflict
from palimpsest_hub.services.git_provider_auth import GITHUB_PROVIDER
from palimpsest_hub.services.github_provider import VERIFICATION_URL, ProviderError

router = APIRouter()


class RepositoryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_url: str = Field(min_length=1, max_length=192)


@router.post("/git-credentials/device", operation_id="start_github_device_authorization")
@limiter.limit("6/hour")
async def start_device(request: Request, actor: dict = Depends(_legacy_writer)):
    credentials, provider = git_links.services()
    try:
        challenge = await credentials.start_device(actor["user_id"], GITHUB_PROVIDER, provider)
    except CredentialConflict:
        raise HTTPException(status_code=409, detail="Git credential identity conflicts with an existing row") from None
    except ProviderError:
        raise HTTPException(status_code=502, detail="GitHub device authorization is unavailable") from None
    return {**challenge, "verification_url": VERIFICATION_URL}


@router.post("/git-credentials/device/{request_id}/poll", operation_id="poll_github_device_authorization")
@limiter.limit("30/minute")
async def poll_device(request: Request, request_id: UUID, actor: dict = Depends(_legacy_writer)):
    credentials, provider = git_links.services()
    value = await credentials.poll_device(actor["user_id"], GITHUB_PROVIDER, provider, str(request_id))
    if value["status"] == "unavailable":
        raise HTTPException(status_code=404, detail="GitHub authorization is no longer available")
    return value


@router.delete("/git-credentials", status_code=204, operation_id="forget_github_credential")
async def forget_credential(actor: dict = Depends(_legacy_writer)):
    credentials, _ = git_links.services()
    await credentials.delete(user_id=actor["user_id"], provider=GITHUB_PROVIDER)
    return Response(status_code=204)


@router.post(
    "/git-repositories",
    status_code=201,
    operation_id="link_github_repository",
    openapi_extra=request_body(RepositoryRequest),
)
@limiter.limit("12/minute")
async def register(request: Request, actor: dict = Depends(_legacy_writer)):
    descriptor = await bounded_json(request, RepositoryRequest, 2048)
    return await git_links.register(actor, descriptor.repo_url)


@router.post(
    "/git-repositories/resolve",
    operation_id="resolve_github_repository",
    openapi_extra=request_body(RepositoryRequest),
)
@limiter.limit("12/minute")
async def resolve(request: Request, actor: dict = Depends(_legacy_writer)):
    descriptor = await bounded_json(request, RepositoryRequest, 2048)
    link, _ = await git_links.linked_source(actor, descriptor.repo_url)
    return git_links.describe(link)


@router.delete("/git-repositories/{link_id}", status_code=204, operation_id="unlink_github_repository")
async def unlink(link_id: UUID, actor: dict = Depends(_legacy_writer)):
    await git_links.unlink(actor, str(link_id))
    return Response(status_code=204)
