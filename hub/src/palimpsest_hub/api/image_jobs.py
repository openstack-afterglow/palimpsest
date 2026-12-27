"""Human-authorized OCI intake and lease-fenced HTTPS image workers."""

from __future__ import annotations

import json
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import select

from palimpsest_hub.api.builds import require_build_lease, require_build_worker, require_claim_identity, worker_capacity
from palimpsest_hub.api.hub import _factory_or_503, _legacy_inventory, _legacy_writer
from palimpsest_hub.auth import package_target_project_id
from palimpsest_hub.config import get_settings
from palimpsest_hub.image_models import PalimpsestHubImageJob
from palimpsest_hub.models import exact_identity
from palimpsest_hub.rate_limit import limiter
from palimpsest_hub.services import devcontainer, git_links
from palimpsest_hub.services import image_jobs as service
from palimpsest_hub.services.digest import normalize_digest
from palimpsest_hub.services.git_source import GitBuildRequest

router = APIRouter()


class SizedRequest(BaseModel):
    # Scheduling advice only: never part of the stored request, its digest or replay binding.
    build_size: Literal["auto", "small", "large"] = "auto"


def requested_size(req):
    """The caller's size hint; a Hub without capacity scheduling refuses it like any other unknown field."""
    if "build_size" in req.model_fields_set and not get_settings().palimpsest_hub_build_capacity_scheduling:
        raise HTTPException(status_code=422, detail="invalid image job descriptor")
    return req.build_size


class RegistryImportRequest(SizedRequest):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}$")
    reference: str = Field(min_length=1, max_length=512)
    platform: Literal["linux/amd64"] = "linux/amd64"
    os_family: str = Field(min_length=1, max_length=128)
    os_version: str = Field(min_length=1, max_length=128)
    metadata: dict = Field(default_factory=dict)
    visibility: Literal["private", "internal", "public"] = "private"


class DockerfileBuildRequest(SizedRequest):
    model_config = ConfigDict(extra="forbid")
    request_id: UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}$")
    dockerfile: str = Field(min_length=1, max_length=1024 * 1024)
    context_digest: str | None = None
    platform: Literal["linux/amd64"] = "linux/amd64"
    os_family: str = Field(min_length=1, max_length=128)
    os_version: str = Field(min_length=1, max_length=128)
    metadata: dict = Field(default_factory=dict)
    visibility: Literal["private", "internal", "public"] = "private"
    target: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
    build_args: dict[str, str] = Field(default_factory=dict, max_length=64)

    @field_validator("context_digest")
    @classmethod
    def context(cls, value):
        if value is not None and normalize_digest(value) is None:
            raise ValueError("context_digest must be sha256:<64hex>")
        return normalize_digest(value) if value else None

    @field_validator("build_args")
    @classmethod
    def args(cls, value):
        import re

        if any(
            not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", key) or len(item.encode()) > 4096
            for key, item in value.items()
        ):
            raise ValueError("invalid or oversized build argument")
        return value


class OutputLayer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    digest: str
    size_bytes: int = Field(gt=0, strict=True)

    @field_validator("digest")
    @classmethod
    def digest_value(cls, value):
        normalized = normalize_digest(value)
        if normalized is None:
            raise ValueError("invalid SHA256 digest")
        return normalized


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    root_digest: str
    manifest_digest: str
    config_digest: str

    @field_validator("root_digest", "manifest_digest", "config_digest")
    @classmethod
    def digest_value(cls, value):
        return OutputLayer.digest_value(value)


class Runtime(BaseModel):
    model_config = ConfigDict(extra="forbid")
    entrypoint: list[str] = Field(default_factory=list, max_length=256)
    cmd: list[str] = Field(default_factory=list, max_length=256)
    env: list[str] = Field(default_factory=list, max_length=1024)
    working_dir: str = Field(default="", max_length=4096)
    user: str = Field(default="", max_length=256)

    @field_validator("entrypoint", "cmd", "env")
    @classmethod
    def strings(cls, value):
        if any("\x00" in item or len(item.encode()) > 16384 for item in value):
            raise ValueError("invalid runtime value")
        return value

    @field_validator("working_dir", "user")
    @classmethod
    def no_nul(cls, value):
        if "\x00" in value:
            raise ValueError("invalid runtime value")
        return value


class CompleteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    layers: list[OutputLayer] = Field(min_length=1, max_length=128)
    source: Source
    runtime: Runtime
    manifest: dict
    devcontainer_config_verified: str | None = None


class Failure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    error_code: Literal["build_failed", "build_timeout", "cleanup_failed", "devcontainer_image_metadata"]


def request_body(model=None, media_type="application/json"):
    schema = model.model_json_schema() if model is not None else {"type": "string", "format": "binary"}
    definitions = schema.pop("$defs", {})

    def inline(value):
        if isinstance(value, list):
            return [inline(item) for item in value]
        if isinstance(value, dict):
            if "$ref" in value:
                return inline(definitions[value["$ref"].rsplit("/", 1)[-1]])
            return {key: inline(item) for key, item in value.items()}
        return value

    return {"requestBody": {"required": True, "content": {media_type: {"schema": inline(schema)}}}}


async def bounded_json(
    request: Request,
    model,
    maximum: int,
    *,
    invalid_detail: str = "invalid image job descriptor",
    prevalidate=None,
):
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > maximum:
            raise HTTPException(status_code=413, detail="request body exceeds byte limit")
        body.extend(chunk)
    try:
        value = json.loads(body)
        if prevalidate is not None:
            prevalidate(value)
        return model.model_validate(value)
    except (ValueError, ValidationError, TypeError, RecursionError):
        # Do not reflect Dockerfile, environment, arguments or submitted credentials.
        raise HTTPException(status_code=422, detail=invalid_detail) from None


def content_descriptor(request: Request, maximum: int, digest: str | None = None):
    expected = normalize_digest(digest or request.headers.get("X-Content-SHA256", ""))
    length = request.headers.get("Content-Length", "")
    if expected is None or len(length) > 20 or not length.isascii() or not length.isdecimal():
        raise HTTPException(status_code=422, detail="SHA256 digest and Content-Length are required")
    size = int(length)
    if size < 1 or size > maximum:
        raise HTTPException(status_code=413, detail="content exceeds byte limit")
    return expected, size


@router.post(
    "/build-contexts",
    status_code=201,
    operation_id="upload_image_build_context",
    openapi_extra=request_body(media_type="application/x-tar"),
)
async def upload_context(request: Request, token_info: dict = Depends(_legacy_writer)):
    if request.headers.get("Content-Type", "").split(";", 1)[0] != "application/x-tar":
        raise HTTPException(status_code=415, detail="build context must be application/x-tar")
    digest, size = content_descriptor(request, get_settings().palimpsest_hub_max_context_bytes)
    return await service.upload_context(request, token_info, digest, size)


@router.post(
    "/registry-imports",
    status_code=202,
    operation_id="create_registry_import",
    openapi_extra=request_body(RegistryImportRequest),
)
async def registry_import(request: Request, token_info: dict = Depends(_legacy_writer)):
    req = await bounded_json(request, RegistryImportRequest, 8192)
    size = requested_size(req)
    payload = req.model_dump(mode="json", exclude={"build_size"})
    payload["reference"] = service.normalize_registry_reference(req.reference)
    job = await service.admit("registry", payload, token_info, requested_size=size)
    return await service.with_size_class(service.serialize_job(job))


@router.post(
    "/dockerfile-builds",
    status_code=202,
    operation_id="create_dockerfile_build",
    openapi_extra=request_body(DockerfileBuildRequest),
)
async def dockerfile_build(request: Request, token_info: dict = Depends(_legacy_writer)):
    req = await bounded_json(request, DockerfileBuildRequest, 2 * 1024 * 1024)
    if len(req.dockerfile.encode()) > 1024 * 1024:
        raise HTTPException(status_code=413, detail="Dockerfile exceeds byte limit")
    size = requested_size(req)
    payload = req.model_dump(mode="json", exclude={"build_size"})
    job = await service.admit("dockerfile", payload, token_info, requested_size=size)
    return await service.with_size_class(service.serialize_job(job))


class GitDockerfileBuildRequest(SizedRequest, GitBuildRequest):
    """A pinned Git checkout plus the image declarations a Dockerfile job needs."""

    request_id: UUID
    name: str = Field(pattern=r"^[a-z0-9][a-z0-9.+-]{0,63}$")
    os_family: str = Field(min_length=1, max_length=128)
    os_version: str = Field(min_length=1, max_length=128)
    metadata: dict = Field(default_factory=dict)
    visibility: Literal["private", "internal", "public"] = "private"
    registered: bool = Field(default=False, strict=True)
    source_mode: Literal["dockerfile", "devcontainer"] = "dockerfile"
    devcontainer_path: str | None = Field(default=None, max_length=1024)


def _validate_git_variant(value):
    if not isinstance(value, dict) or value.get("source_mode") != "devcontainer":
        return
    fields = {"dockerfile_path", "context_subdir", "dockerfile", "target", "build_args", "context_digest"}
    if fields.intersection(value):
        error = devcontainer.DevcontainerError(
            [
                devcontainer.Diagnostic(
                    "devcontainer_conflict", "", "Native build inputs cannot override devcontainer import"
                )
            ]
        )
        raise HTTPException(error.status, error.detail)


@router.post(
    "/git-builds",
    status_code=202,
    operation_id="create_git_dockerfile_build",
    openapi_extra=request_body(GitDockerfileBuildRequest),
)
@limiter.limit("6/hour")
async def git_dockerfile_build(request: Request, token_info: dict = Depends(_legacy_writer)):
    req = await bounded_json(request, GitDockerfileBuildRequest, 64 * 1024, prevalidate=_validate_git_variant)
    job = await service.admit_git_dockerfile(req, token_info, requested_size=requested_size(req))
    return await service.with_size_class(service.serialize_job(job, include_linked_git=True))


@router.get("/image-jobs", operation_id="list_image_jobs")
async def list_jobs(limit: int = Query(50, ge=1, le=100), token_info: dict = Depends(_legacy_inventory)):
    async with _factory_or_503()() as session:
        rows = (
            await session.scalars(
                select(PalimpsestHubImageJob)
                .where(
                    exact_identity(PalimpsestHubImageJob.project_id, package_target_project_id(token_info)),
                    exact_identity(PalimpsestHubImageJob.created_by, token_info["user_id"]),
                )
                .order_by(PalimpsestHubImageJob.created_at.desc(), PalimpsestHubImageJob.id.desc())
                .limit(limit)
            )
        ).all()
    return await service.with_size_class([service.serialize_job(row) for row in rows])


@router.get("/image-jobs/{job_id}", operation_id="get_image_job")
@limiter.limit("30/minute")
async def get_job(request: Request, job_id: UUID, token_info: dict = Depends(_legacy_inventory)):
    async with _factory_or_503()() as session:
        row = await session.get(PalimpsestHubImageJob, str(job_id))
        if (
            row is None
            or row.project_id != package_target_project_id(token_info)
            or row.created_by != token_info["user_id"]
        ):
            raise HTTPException(status_code=404, detail="image job not found")
    git = service.linked_git_provenance(row)
    if git is None:
        return await service.with_size_class(service.serialize_job(row, owner_detail=True))
    try:
        link, _ = await git_links.linked_source(
            token_info, git["repo_url"], revision=git["revision"], provenance_repository_id=git["repository_id"]
        )
    except HTTPException as exc:
        if exc.status_code not in (403, 404, 503):
            raise
        return await service.with_size_class(service.serialize_job(row))
    linked = link.repository_id == git["repository_id"]
    return await service.with_size_class(service.serialize_job(row, include_linked_git=linked, owner_detail=True))


@router.delete("/image-jobs/{job_id}", status_code=204, operation_id="delete_image_job")
@limiter.limit("30/minute")
async def delete_job(request: Request, job_id: UUID, token_info: dict = Depends(_legacy_writer)) -> Response:
    """Delete the caller's finished image job and the image it published; bytes stay."""
    await service.delete_job(str(job_id), token_info)
    return Response(status_code=204)


@router.post(
    "/image-worker/claim", status_code=202, dependencies=[Depends(require_build_worker)], operation_id="claim_image_job"
)
async def claim(identity: tuple[str, int] = Depends(require_claim_identity), capacity: str = Depends(worker_capacity)):
    result = await service.claim(*identity, capacity=capacity)
    return result if result is not None else Response(status_code=204)


@router.get("/image-worker/demand", dependencies=[Depends(require_build_worker)], operation_id="get_build_demand")
async def build_demand(response: Response):
    """Queue totals for the build-worker scaler; may first retry a few size lookups."""
    response.headers["Cache-Control"] = "no-store"
    return await service.demand()


@router.get("/image-worker/claim", operation_id="recover_image_job_claim")
async def recover_claim(response: Response, identity: tuple[str, int] = Depends(require_claim_identity)):
    """Settle this sequence, fencing an unseen POST; this is NOT a read-only probe."""
    response.headers["Cache-Control"] = "no-store"
    return await service.claim(*identity, recover=True)


@router.get("/image-worker/jobs/{job_id}", operation_id="image_worker_job_status")
async def status(job_id: UUID, response: Response, lease: str = Depends(require_build_lease)):
    # Progress is serialized with publication; never reuse an intermediary's
    # stale absence receipt to decide whether a mutation is needed.
    response.headers["Cache-Control"] = "no-store"
    return service.serialize_job(await service.worker_status(str(job_id), lease), worker=True)


@router.get("/image-worker/jobs/{job_id}/inputs/{digest}", operation_id="download_image_job_input")
async def download_input(job_id: UUID, digest: str, lease: str = Depends(require_build_lease)):
    normalized = normalize_digest(digest)
    if normalized is None:
        raise HTTPException(status_code=404, detail="image job input not found")
    return await service.download_context(str(job_id), lease, normalized)


@router.put(
    "/image-worker/jobs/{job_id}/outputs/{digest}",
    operation_id="stage_image_job_output",
    openapi_extra=request_body(media_type="application/octet-stream"),
)
async def stage_output(job_id: UUID, digest: str, request: Request, lease: str = Depends(require_build_lease)):
    expected, size = content_descriptor(request, get_settings().palimpsest_hub_max_blob_bytes, digest)
    return service.serialize_job(await service.stage_output(str(job_id), lease, request, expected, size))


@router.post(
    "/image-worker/jobs/{job_id}/publication-intent",
    operation_id="bind_image_job_publication",
    openapi_extra=request_body(CompleteRequest),
)
async def publication_intent(job_id: UUID, request: Request, lease: str = Depends(require_build_lease)):
    req = await bounded_json(request, CompleteRequest, 512 * 1024)
    return service.serialize_job(
        await service.publication_intent(str(job_id), lease, req.model_dump(mode="json", exclude_none=True)),
        worker=True,
    )


@router.post(
    "/image-worker/jobs/{job_id}/complete",
    operation_id="complete_image_job",
    openapi_extra=request_body(CompleteRequest),
)
async def complete(job_id: UUID, request: Request, lease: str = Depends(require_build_lease)):
    req = await bounded_json(request, CompleteRequest, 512 * 1024)
    return service.serialize_job(
        await service.complete(str(job_id), lease, req.model_dump(mode="json", exclude_none=True)), worker=True
    )


@router.post("/image-worker/jobs/{job_id}/fail", operation_id="fail_image_job", openapi_extra=request_body(Failure))
async def fail(job_id: UUID, request: Request, lease: str = Depends(require_build_lease)):
    req = await bounded_json(request, Failure, 1024)
    return service.serialize_job(await service.fail(str(job_id), lease, req.error_code), worker=True)
