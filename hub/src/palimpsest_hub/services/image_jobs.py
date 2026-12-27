"""SQL-fenced, private, atomic multi-layer OCI intake publication.

CAS stages are durable references, not public layer records. Failed attempts retain
references for conservative GC; temporary upload files are always removed.
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import math
import tarfile
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import PurePosixPath
from uuid import uuid4

from fastapi import HTTPException, Request
from sqlalchemy import case, func, literal, or_, select, union_all
from starlette.responses import StreamingResponse

from palimpsest_hub.api.hub import (
    _discard_unregistered_blob,
    _factory_or_503,
    _legacy_writer,
    _locked_blob,
    _locked_blobs,
    _locked_file,
    _run_blocking,
    _store_or_503,
)
from palimpsest_hub.auth import (
    get_package_member_info,
    package_target_project_id,
    revalidate_package_admin,
    validate_token,
)
from palimpsest_hub.config import configured_image_source_policy, get_settings
from palimpsest_hub.git_models import GitContext
from palimpsest_hub.image_models import (
    LEGACY_JOB_VISIBILITY,
    PalimpsestHubBuildContext,
    PalimpsestHubImageJob,
    PalimpsestHubImageJobSize,
)
from palimpsest_hub.models import PalimpsestHubBuild, exact_identity
from palimpsest_hub.services import build_size, claim_recovery, devcontainer, git_links
from palimpsest_hub.services.blob_references import retain_blob
from palimpsest_hub.services.digest import compute_config_digest
from palimpsest_hub.services.git_context import ContextError
from palimpsest_hub.services.git_context_retention import RetainedContext, fits_project_retention_cap
from palimpsest_hub.services.git_source import GitSourceError, host_allowed
from palimpsest_hub.services.git_staging import (
    GitStagingUnavailable,
    PreparedGitContext,
    prepare_git_context,
    stage_git_context,
)
from palimpsest_hub.services.hub_store import HubStoreError
from palimpsest_hub.services.published_images import IMAGE_MUTEX
from palimpsest_hub.services.worker_leases import sql_mutex

logger = logging.getLogger(__name__)
# An unknown size is looked up again after this time, while its job is still queued.
REMEASURE_SECONDS = 20


def now():
    return datetime.now(UTC)


def _valid_os_declarations(payload):
    # Match manifest byte/NUL bounds and the worker's nonblank requirement.
    for name in ("os_family", "os_version"):
        value = payload.get(name)
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            return False
        try:
            if len(value.encode("utf-8")) > 128:
                return False
        except UnicodeError:
            return False
    return True


def _has_publication_declarations(job):
    # Historical jobs cannot borrow an actor or invented OS declarations.
    return isinstance(job.created_by, str) and bool(job.created_by.strip()) and _valid_os_declarations(job.request_json)


def iso(value):
    return value.replace(tzinfo=UTC).isoformat() if value is not None else None


def linked_git_provenance(row):
    if row.kind != "dockerfile":
        return None
    git = (row.request_json or {}).get("git")
    return git if isinstance(git, dict) and "repository_id" in git else None


def _git_provenance(row):
    """The commit a Git-built job was built from; None for every other job."""
    if row.kind != "dockerfile":
        return None
    git = (row.request_json or {}).get("git")
    if not isinstance(git, dict):
        return None
    return {key: git.get(key) for key in ("repo_url", "revision", "context_subdir", "dockerfile_path")}


def serialize_job(row, *, worker=False, include_linked_git=False, owner_detail=False):
    result = row.result_json if row.status == "complete" else None
    # Pre-publication-era completed jobs are historical execution receipts, not
    # catalog images. Do not manufacture a reusable image ID for those rows.
    published_image_id = row.id if isinstance((result or {}).get("manifest"), dict) else None
    if result and not worker:
        runtime = result["runtime"]
        result = {
            "source": result["source"],
            "runtime": {
                "entrypoint": runtime["entrypoint"],
                "cmd": runtime["cmd"],
                "working_dir": runtime["working_dir"],
                "user": runtime["user"],
                "env_names": [
                    item.partition("=")[0]
                    for item in runtime["env"]
                    if "=" in item and item.partition("=")[0].isascii() and item.partition("=")[0].isidentifier()
                ],
            },
        }
    linked_git = not worker and linked_git_provenance(row) is not None
    value = {
        "id": row.id,
        "name": row.name,
        "kind": row.kind,
        "visibility": row.visibility,
        "status": row.status,
        "request_id": row.request_id,
        "request_digest": row.request_digest,
        "output_digests": row.output_digests,
        "published_image_id": published_image_id,
        "git": None if worker or (linked_git and not include_linked_git) else _git_provenance(row),
        "result": result,
        "error_code": row.error_code,
        "created_at": iso(row.created_at),
        "started_at": iso(row.started_at),
        "completed_at": iso(row.completed_at),
    }
    provenance = (row.request_json or {}).get("devcontainer") if not worker and row.kind == "dockerfile" else None
    if provenance is not None:
        value["devcontainer"] = {"version": provenance["version"]}
        if not linked_git or include_linked_git:
            value["devcontainer"].update(
                (key, provenance[key])
                for key in ("selected_path", "config_digest", "plan_digest", "ignore_digest", "notices")
            )
            if owner_detail and provenance["version"] == devcontainer.VOLUME_POLICY_VERSION:
                profile = provenance["profile"]
                if devcontainer.profile_digest(provenance["version"], profile) == provenance["profile_digest"]:
                    value["devcontainer"]["mounts"] = [
                        {key: mount[key] for key in ("source", "target", "readonly")}
                        for mount in profile.get("mounts", [])
                    ]
    if linked_git:
        value["registered_git"] = True
        if value["git"] is not None:
            value["git"]["context_digest"] = row.request_json["context_digest"]
    if worker:
        value["publication"] = {
            "version": 1,
            "deadline": iso(row.lease_expires_at),
            "result_digest": compute_config_digest(row.result_json) if row.result_json else None,
            "staged_outputs": [
                {"digest": item["digest"], "size_bytes": item["size_bytes"]} for item in row.staged_outputs
            ],
        }
    return value


def normalize_registry_reference(value: str, hosts=None) -> str:
    """Bound the transport authority without importing worker/client executors.

    The worker independently resolves this canonical reference using the existing
    anonymous OCI resolver. Controller images intentionally contain only Hub.
    """
    import re

    if (
        not isinstance(value, str)
        or not value
        or len(value) > 512
        or not value.isascii()
        or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value)
        or "://" in value
        or "\\" in value
        or value.count("@") > 1
    ):
        raise HTTPException(status_code=422, detail="invalid registry reference")
    name_tag, separator, pin = value.partition("@")
    if separator and not re.fullmatch(r"sha256:[0-9a-fA-F]{64}", pin):
        raise HTTPException(status_code=422, detail="invalid registry digest")
    tag = None
    name = name_tag
    if name_tag.rfind(":") > name_tag.rfind("/"):
        name, tag = name_tag.rsplit(":", 1)
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}", tag):
            raise HTTPException(status_code=422, detail="invalid registry tag")
    first = name.partition("/")[0]
    explicit = "/" in name and ("." in first or ":" in first or first == "localhost" or first.startswith("["))
    authority, repository = name.split("/", 1) if explicit else ("docker.io", name)
    authority = authority.lower()
    allowed = hosts if hosts is not None else get_settings().palimpsest_hub_registry_hosts
    if authority not in allowed:
        raise HTTPException(status_code=422, detail="registry host is not allowed")
    if (
        not repository
        or len(repository) > 255
        or any(not re.fullmatch(r"[a-z0-9]+(?:(?:[._]|__|[-]+)[a-z0-9]+)*", part) for part in repository.split("/"))
    ):
        raise HTTPException(status_code=422, detail="invalid registry repository")
    if authority == "docker.io" and "/" not in repository:
        repository = "library/" + repository
    if tag is None and not separator:
        tag = "latest"
    return (
        authority
        + "/"
        + repository
        + ((":" + tag) if tag is not None else "")
        + (("@" + pin.lower()) if separator else "")
    )


def require_configured_policy(policy):
    if not policy.rules:
        raise HTTPException(status_code=503, detail="image source policy is not configured")


def admit_sources(kind, payload, policy, hosts):
    """Early-check literal image inputs; BuildKit fences resolved dynamic inputs."""

    from palimpsest_local.registry import RegistryError, default_registry_config, resolve_image_reference

    require_configured_policy(policy)

    def admit(reference):
        canonical = normalize_registry_reference(reference, hosts)
        try:
            policy.admit(resolve_image_reference(canonical, default_registry_config(), environment={}))
        except RegistryError:
            raise HTTPException(status_code=422, detail="image source is not allowed by operator policy") from None
        return canonical

    if kind == "registry":
        return {**payload, "reference": admit(payload["reference"])}
    # This is deliberately not a Dockerfile interpreter. Literal FROM and
    # external COPY/ADD --from inputs can fail before queue/context effects;
    # ARG expansion, stage aliases and all actual resolutions are enforced by
    # the exact BuildKit source-policy transport at solve time.
    from palimpsest_local.buildkit import (
        _FROM_RE,
        _PARSER_DIRECTIVE_RE,
        _copy_from_sources,
        _instruction_leading_options,
        _is_instruction,
        _logical_dockerfile_text_lines,
    )
    from palimpsest_local.errors import ArtifactValidationError

    lines = _logical_dockerfile_text_lines(payload["dockerfile"])
    stages = {match[2].lower() for line in lines if (match := _FROM_RE.fullmatch(line)) is not None and match[2]}

    def literal(source):
        if "$" not in source and not source.isdecimal() and source.lower() not in stages:
            admit(source)

    for line in lines:
        directive = _PARSER_DIRECTIVE_RE.fullmatch(line)
        if directive:
            if directive[1].lower() == "escape":
                break  # Non-default parser semantics belong to the actual solve.
            # The fixed built-in frontend uses cmdline= and does not resolve a
            # syntax image. Do not impose permission for an unused header.
            continue
        match = _FROM_RE.fullmatch(line)
        if match:
            if match[1].lower() != "scratch":
                literal(match[1])
            continue
        if "<<" in line:
            break  # Do not mistake heredoc payload text for image instructions.
        try:
            if _is_instruction(line, "COPY") or _is_instruction(line, "ADD"):
                for source in _copy_from_sources(line):
                    literal(source)
            if _is_instruction(line, "RUN"):
                for option in _instruction_leading_options(line, "RUN"):
                    if not option.lower().startswith("--mount="):
                        continue
                    for field in option.split("=", 1)[1].strip("\"'").split(","):
                        key, separator, source = field.partition("=")
                        if separator and key.strip().lower() == "from":
                            literal(source.strip().strip("\"'"))
        except ArtifactValidationError:
            continue  # Ambiguous quoted flags are fenced by BuildKit, not guessed.
    return payload


def bound_source_policy(payload, settings):
    """Verify persisted operator provenance without widening a queued request."""
    from palimpsest_local.image_source_policy import image_source_policy_from_dict
    from palimpsest_local.registry import RegistryError

    try:
        policy = image_source_policy_from_dict(payload.get("source_policy"))
        if (
            not policy.rules
            or payload.get("source_policy_digest") != policy.digest
            or policy != configured_image_source_policy(settings)
        ):
            raise ValueError("image source policy changed")
    except (RegistryError, ValueError):
        raise HTTPException(status_code=409, detail="image source policy binding changed") from None
    return policy


def require_result_policy(job, descriptor):
    metadata = descriptor.get("manifest", {}).get("source", {}).get("metadata", {})
    if (
        metadata.get("source_policy") != job.request_json.get("source_policy")
        or metadata.get("source_policy_digest") != job.request_json.get("source_policy_digest")
        or job.request_json.get("source_policy") is None
    ):
        raise HTTPException(status_code=409, detail="image result source policy binding changed")
    proof = descriptor.get("devcontainer_config_verified")
    if "devcontainer" in job.request_json:
        if not proof or proof != descriptor.get("source", {}).get("config_digest"):
            raise HTTPException(409, "Managed result requires verified exact OCI config without devcontainer.metadata")
    elif proof is not None:
        raise HTTPException(409, "Unexpected managed config proof")


async def fresh_writer(token_info):
    if token_info.get("is_package_system_admin"):
        current = await revalidate_package_admin(token_info)
    else:
        original = await asyncio.to_thread(validate_token, token_info["token"], token_info["project_id"])
        if original.get("user_id") != token_info["user_id"] or original.get("project_id") != token_info["project_id"]:
            raise HTTPException(status_code=403, detail="image job subject identity changed")
        current = await get_package_member_info(token_info=original)
    await _legacy_writer(current)
    if (
        package_target_project_id(current) != package_target_project_id(token_info)
        or current["user_id"] != token_info["user_id"]
    ):
        raise HTTPException(status_code=403, detail="image job authority changed")
    return current


def _preflight(kind, payload):
    """Cheap gates that must pass before any context, Git fetch or queue effect."""
    if not _valid_os_declarations(payload):
        raise HTTPException(
            status_code=422, detail="OS declarations must be nonblank, NUL-free and at most 128 UTF-8 bytes"
        )
    settings = get_settings()
    if not settings.palimpsest_hub_build_worker_key.get_secret_value():
        raise HTTPException(status_code=503, detail="isolated image worker is not configured")
    if "source_policy" in payload or "source_policy_digest" in payload:
        raise HTTPException(status_code=422, detail="image source policy is operator-controlled")
    return settings, configured_image_source_policy(settings)


async def admit(kind, payload, token_info, *, managed: PreparedGitContext | None = None, requested_size="auto"):
    settings, policy = _preflight(kind, payload)
    if kind == "registry":
        payload = {**payload, "reference": normalize_registry_reference(payload["reference"])}
    project = package_target_project_id(token_info)
    payload = {**payload, "visibility": payload.get("visibility", "private")}
    from palimpsest_hub.services.published_images import visibility_value

    visibility_value(payload["visibility"])

    caller_descriptor = {"kind": kind, **payload}
    context_digest = payload.get("context_digest")
    store = _store_or_503()
    async with (
        _locked_blobs(store, [context_digest] if context_digest else []),
        sql_mutex(_factory_or_503(), git_links.project_mutex(project)) as session,
    ):
        existing = await session.scalar(
            select(PalimpsestHubImageJob).where(
                exact_identity(PalimpsestHubImageJob.project_id, project),
                PalimpsestHubImageJob.request_id == payload["request_id"],
            )
        )
        if existing is not None:
            stored_descriptor = {"kind": existing.kind, **existing.request_json}
            stored_caller_descriptor = {
                key: value
                for key, value in stored_descriptor.items()
                if key not in ("source_policy", "source_policy_digest")
            }
            if (
                existing.created_by != token_info["user_id"]
                or existing.request_digest != compute_config_digest(stored_descriptor)
                or stored_caller_descriptor != caller_descriptor
            ):
                raise HTTPException(status_code=409, detail="request_id is already bound to another descriptor")
            return existing
        payload = admit_sources(kind, payload, policy, settings.palimpsest_hub_registry_hosts)
        payload = {**payload, "source_policy": policy.to_dict(), "source_policy_digest": policy.digest}
        fingerprint = compute_config_digest({"kind": kind, **payload})
        if managed is not None:
            git = payload["git"]
            if "repository_id" in git:
                link = await git_links.find_link(session, project, git["repo_url"])
                if link is None or link.repository_id != git["repository_id"]:
                    raise HTTPException(status_code=404, detail="GitHub repository link not found")
            elif "devcontainer" not in payload:
                raise HTTPException(status_code=409, detail="managed Git context has no admitted source")
            retained = await session.execute(
                select(GitContext.digest, GitContext.size_bytes)
                .where(exact_identity(GitContext.project_id, project), GitContext.released_at.is_(None))
                .distinct()
            )
            size = managed.context.size_bytes
            if not fits_project_retention_cap(
                RetainedContext(project, context_digest, size),
                (RetainedContext(project, digest, length) for digest, length in retained),
            ):
                raise HTTPException(status_code=413, detail="project retained Git contexts exceed quota")
        elif context_digest:
            context = await session.get(
                PalimpsestHubBuildContext,
                {"project_id": project, "digest": context_digest, "created_by": token_info["user_id"]},
            )
            if (
                context is None
                or context.project_id != project
                or context.created_by != token_info["user_id"]
                or not store.exists(context_digest)
            ):
                raise HTTPException(status_code=404, detail="build context not found")
        count = await session.scalar(
            select(func.count())
            .select_from(PalimpsestHubImageJob)
            .where(
                exact_identity(PalimpsestHubImageJob.project_id, project),
                PalimpsestHubImageJob.status.in_(("queued", "building")),
            )
        )
        if count >= 4:
            raise HTTPException(status_code=429, detail="project image queue is full")
        await fresh_writer(token_info)
        row = PalimpsestHubImageJob(
            id=str(uuid4()),
            project_id=project,
            created_by=token_info["user_id"],
            request_id=payload["request_id"],
            kind=kind,
            name=payload["name"],
            visibility=payload["visibility"],
            request_digest=fingerprint,
            request_json=payload,
            context_digest=context_digest,
            status="queued",
            staged_outputs=[],
            output_digests=[],
            created_at=now(),
        )
        session.add(row)
        if managed is not None:
            session.add(
                GitContext(
                    id=row.id, project_id=project, created_by=row.created_by, digest=context_digest, size_bytes=size
                )
            )
            await retain_blob(session, context_digest, "git-context", row.id)
        if context_digest:
            await retain_blob(session, context_digest, "image-job", row.id)
        if managed is not None:
            # Validate and flush SQL before publishing bytes. An uncertain commit
            # must leave the blob intact; an older attempt could still own it.
            await session.flush()
            await _run_blocking(store.publish_verified, managed.source, managed.verified)
        if settings.palimpsest_hub_build_capacity_scheduling:
            session.add(
                PalimpsestHubImageJobSize(
                    job_id=row.id,
                    requested=requested_size,
                    measured="unknown",
                    size_class=build_size.effective(requested_size, "unknown"),
                    checked_at=now(),
                )
            )
        await session.commit()
    if settings.palimpsest_hub_build_capacity_scheduling:
        await measure_size(row.id)
    return row


async def measure_size(job_id):
    """Look up a queued job's input size outside every lock and record it, unless the job starts meanwhile.

    The job is already admitted, so nothing here may fail the request; `demand` tries an unknown size again.
    """
    settings = get_settings()
    try:
        async with _factory_or_503()() as session:
            job = await session.get(PalimpsestHubImageJob, job_id)
            if job is None or job.status != "queued":
                return
            context = await context_for(session, job)
        try:
            measured = await build_size.classify(
                job.kind,
                job.request_json,
                context["size_bytes"] if context else 0,
                settings,
                normalize_registry_reference,
            )
        except Exception as exc:
            logger.warning("Image size classification failed: %s", type(exc).__name__)
            measured = "unknown"
        async with _factory_or_503()() as session:
            # The row lock orders this with a claim and with the same measurement by another API replica.
            job = await session.get(PalimpsestHubImageJob, job_id, with_for_update=True)
            if job is None or job.status != "queued":
                return
            size = await session.get(PalimpsestHubImageJobSize, job_id)
            if size is None:
                size = PalimpsestHubImageJobSize(job_id=job_id, requested="auto")
                session.add(size)
            size.measured, size.checked_at = measured, now()
            size.size_class = build_size.effective(size.requested, measured)
            await session.commit()
    except Exception as exc:
        logger.warning("Image size was not recorded: %s", type(exc).__name__)


async def with_size_class(value):
    """Add the scheduling class to owner job responses, only where scheduling is enabled."""
    if not get_settings().palimpsest_hub_build_capacity_scheduling:
        return value
    jobs = value if isinstance(value, list) else [value]
    async with _factory_or_503()() as session:
        rows = await session.scalars(
            select(PalimpsestHubImageJobSize).where(PalimpsestHubImageJobSize.job_id.in_([job["id"] for job in jobs]))
        )
        sizes = {row.job_id: row for row in rows}
    for job in jobs:
        size = sizes.get(job["id"])
        job["build_size_class"] = "unknown" if size is None or size.measured == "unknown" else size.size_class
    return value


def validate_context(path):
    settings = get_settings()
    members = 0
    expanded = 0
    paths = {}
    links = {}

    def target_parts(parent, target):
        if not target or target.startswith("/") or "\\" in target or "\x00" in target:
            raise ValueError("unsafe context symlink")
        parts = list(parent)
        for part in target.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if not parts:
                    raise ValueError("escaping context symlink")
                parts.pop()
            else:
                parts.append(part)
        return tuple(parts)

    try:
        with tarfile.open(path, mode="r:") as archive:
            for member in archive:
                members += 1
                raw = member.name
                parsed = PurePosixPath(raw)
                if members > settings.palimpsest_hub_max_context_members:
                    raise ValueError("too many context members")
                if raw in (".", "./") and member.isdir():
                    continue
                name = str(parsed)
                if (
                    not raw
                    or len(raw) > 4096
                    or "\\" in raw
                    or "\x00" in raw
                    or parsed.is_absolute()
                    or ".." in parsed.parts
                    or name in paths
                    or member.size < 0
                    or not (member.isfile() or member.isdir() or member.issym())
                    or member.issparse()
                ):
                    raise ValueError("unsafe context member")
                paths[name] = "directory" if member.isdir() else "symlink" if member.issym() else "file"
                if member.issym():
                    target_parts(parsed.parts[:-1], member.linkname)
                    if len(member.linkname) > 4096:
                        raise ValueError("oversized context symlink")
                    links[parsed.parts] = member.linkname.split("/")
                expanded += member.size
                if expanded > settings.palimpsest_hub_max_context_expanded_bytes:
                    raise ValueError("expanded context too large")
        # Extraction is physical files/directories first, then links. No archive
        # member may write through a file/symlink ancestor, regardless of order.
        for name in paths:
            for ancestor in PurePosixPath(name).parents:
                if str(ancestor) != "." and paths.get(str(ancestor), "directory") != "directory":
                    raise ValueError("non-directory context ancestor")
        # Resolve contextual link chains without touching the controller filesystem.
        for name in links:
            seen = set()
            pending = list(name)
            resolved = []
            while pending:
                part, *pending = pending
                if part in ("", "."):
                    continue
                if part == "..":
                    if not resolved:
                        raise ValueError("escaping context symlink")
                    resolved.pop()
                    continue
                resolved.append(part)
                key = tuple(resolved)
                if key in links:
                    if key in seen or len(seen) >= 40:
                        raise ValueError("context symlink cycle or excessive depth")
                    seen.add(key)
                    resolved.pop()
                    pending = links[key] + pending
    except (tarfile.TarError, OSError, ValueError):
        raise HTTPException(status_code=422, detail="invalid or unsafe build context tar") from None


async def receive(store, request, digest, size, deadline, *, context=False, squashfs=True):
    staging = uuid4().hex
    try:
        await _run_blocking(store.start_upload, staging)
        try:
            async with asyncio.timeout(max(0, (deadline - now()).total_seconds())):
                count = 0
                async for chunk in request.stream():
                    count += len(chunk)
                    if count > size:
                        raise HTTPException(status_code=413, detail="content exceeds declared size")
                    if chunk:
                        await _run_blocking(store.append_upload, staging, chunk)
        except TimeoutError:
            raise HTTPException(status_code=409, detail="content transfer deadline expired") from None
        if count != size:
            raise HTTPException(status_code=422, detail="content size mismatch")
        path = store.upload_path(staging)
        verified = await _run_blocking(store.inspect_file, path, max_bytes=size)
        if verified.blob_digest != digest:
            raise HTTPException(status_code=422, detail="content digest mismatch")
        if context:
            await _run_blocking(validate_context, path)
        elif squashfs:

            def magic():
                with path.open("rb") as handle:
                    return handle.read(4) == b"hsqs"

            if not await _run_blocking(magic):
                raise HTTPException(status_code=422, detail="output is not SquashFS")
        yield path, verified
    except HubStoreError:
        raise HTTPException(status_code=422, detail="content could not be verified") from None
    finally:
        await _run_blocking(store.abort_upload, staging)


_receive = asynccontextmanager(receive)


async def register_context_blob(store, token_info, project, digest, size, *, created):
    """Record ownership of a verified context blob; discard it again if registration never committed."""
    commit_started = False
    try:
        async with sql_mutex(_factory_or_503(), git_links.project_mutex(project)) as session:
            context = await session.get(
                PalimpsestHubBuildContext,
                {"project_id": project, "digest": digest, "created_by": token_info["user_id"]},
            )
            if context is not None and (
                context.project_id != project
                or context.created_by != token_info["user_id"]
                or context.size_bytes != size
            ):
                raise HTTPException(status_code=409, detail="build context descriptor conflicts")
            await fresh_writer(token_info)
            if context is None:
                session.add(
                    PalimpsestHubBuildContext(
                        project_id=project, digest=digest, size_bytes=size, created_by=token_info["user_id"]
                    )
                )
            await retain_blob(session, digest, "context", digest)
            commit_started = True
            await session.commit()
    except BaseException:
        if created and not commit_started:
            await _discard_unregistered_blob(store, _factory_or_503(), digest)
        raise


async def upload_context(request, token_info, digest, size):
    store = _store_or_503()
    project = package_target_project_id(token_info)
    async with (
        _locked_file(store, lambda: store.acquire_package_lock("image-context:" + project, blocking=False)),
        _receive(store, request, digest, size, now() + timedelta(seconds=300), context=True) as (path, verified),
        _locked_blob(store, digest),
    ):
        created = await _run_blocking(store.publish_verified, path, verified)
        await register_context_blob(store, token_info, project, digest, size, created=created)
    return {"digest": digest, "size_bytes": size}


async def _git_receipt_replay(req, token_info, project, *, repository_id=None):
    """Return the job already admitted for this request_id, or refuse a reused id; None if new.

    Runs before any fetch, so an identical retry costs no network or DNS work.
    """
    async with _factory_or_503()() as session:
        existing = await session.scalar(
            select(PalimpsestHubImageJob).where(
                exact_identity(PalimpsestHubImageJob.project_id, project),
                PalimpsestHubImageJob.request_id == str(req.request_id),
            )
        )
    if existing is None:
        return None
    stored = existing.request_json or {}
    git = stored.get("git") or {}
    profile = stored.get("devcontainer")
    managed = req.source_mode == "devcontainer"
    same = (
        existing.kind == "dockerfile"
        and existing.created_by == token_info["user_id"]
        and git.get("repo_url") == req.repo_url
        and git.get("repository_id") == repository_id
        and git.get("revision") == req.revision
        and (profile is not None) == managed
        and (
            profile.get("selector") == req.devcontainer_path
            if managed and profile is not None
            else git.get("context_subdir") == req.context_subdir and git.get("dockerfile_path") == req.dockerfile_path
        )
        and existing.request_digest == compute_config_digest({"kind": existing.kind, **stored})
        and stored.get("name") == req.name
        and stored.get("os_family") == req.os_family
        and stored.get("os_version") == req.os_version
        and stored.get("metadata", {}) == req.metadata
        and stored.get("visibility") == req.visibility
    )
    if not same:
        if managed:
            _refuse_devcontainer(
                "devcontainer_conflict", "", "Request ID is already bound to another descriptor", status=409
            )
        raise HTTPException(status_code=409, detail="request_id is already bound to another descriptor")
    return existing


def _git_payload(req, staged, *, repository_id=None):
    git = {
        "repo_url": req.repo_url,
        "revision": staged.revision,
        "context_subdir": req.context_subdir,
        "dockerfile_path": req.dockerfile_path,
    }
    if repository_id is not None:
        git["repository_id"] = repository_id
    payload = {
        "request_id": str(req.request_id),
        "name": req.name,
        "dockerfile": staged.dockerfile_text,
        "context_digest": staged.blob_digest,
        "platform": "linux/amd64",
        "os_family": req.os_family,
        "os_version": req.os_version,
        "metadata": req.metadata,
        "visibility": req.visibility,
        "git": git,
    }
    if staged.devcontainer is not None:
        plan = staged.plan
        git.update(context_subdir=plan.build.context, dockerfile_path=plan.build.dockerfile)
        payload.update(
            devcontainer={**staged.devcontainer, "selector": req.devcontainer_path},
            build_args=dict(plan.build.args),
            target=plan.build.target,
        )
    return payload


def _refuse_devcontainer(code, pointer, message, *, status=422):
    error = devcontainer.DevcontainerError([devcontainer.Diagnostic(code, pointer, message)], status=status)
    raise HTTPException(error.status, error.detail)


async def admit_git_dockerfile(req, token_info, *, requested_size="auto"):
    """Stage a pinned Git checkout as an owned context, then admit a Dockerfile job for it."""

    import_devcontainer = req.source_mode == "devcontainer"
    if import_devcontainer:
        if req.visibility != "private":
            _refuse_devcontainer(
                "devcontainer_policy_denied", "/visibility", "Managed devcontainer publication must be private"
            )
        if req.devcontainer_path is not None and not devcontainer.config_path(req.devcontainer_path):
            _refuse_devcontainer("devcontainer_invalid", "/devcontainer_path", "Unsupported config path")
    elif req.devcontainer_path is not None:
        _refuse_devcontainer(
            "devcontainer_conflict", "/devcontainer_path", "Config selection requires devcontainer source mode"
        )
    declarations = {"os_family": req.os_family, "os_version": req.os_version}
    settings = get_settings()
    if not import_devcontainer:
        settings, policy = _preflight("dockerfile", declarations)
        require_configured_policy(policy)
    if req.credential_ref is not None:
        raise HTTPException(status_code=422, detail="caller-supplied credential_ref is not accepted")
    store = _store_or_503()
    project = package_target_project_id(token_info)
    options = {
        "allowed_hosts": settings.palimpsest_hub_git_allowed_hosts,
        "store": store,
        "max_context_bytes": settings.palimpsest_hub_max_context_bytes,
        "max_members": settings.palimpsest_hub_max_context_members,
        "max_expanded_bytes": settings.palimpsest_hub_max_context_expanded_bytes,
    }
    async with _locked_file(store, lambda: store.acquire_package_lock("image-context:" + project, blocking=False)):
        repository_id = None
        token = None
        if req.registered:
            if not host_allowed("github.com", 443, options["allowed_hosts"]):
                raise HTTPException(status_code=503, detail="linked GitHub builds are not enabled on this Hub")
            req = req.model_copy(update={"repo_url": git_links.canonical_repository(req.repo_url)})
            link, token = await git_links.linked_source(token_info, req.repo_url, revision=req.revision)
            repository_id = link.repository_id
        replayed = await _git_receipt_replay(req, token_info, project, repository_id=repository_id)
        if replayed is not None:
            return replayed
        if import_devcontainer:
            _, policy = _preflight("dockerfile", declarations)
            require_configured_policy(policy)
        try:
            if token is not None or import_devcontainer:
                extra = {"github_user_token": token.value} if token is not None else {}
                if import_devcontainer:
                    extra.update(import_devcontainer=True, config_selector=req.devcontainer_path)
                    if settings.palimpsest_hub_devcontainer_volume_policy_enabled:
                        extra["policy_version"] = devcontainer.VOLUME_POLICY_VERSION
                async with prepare_git_context(req, **options, **extra) as prepared:
                    return await admit(
                        "dockerfile",
                        _git_payload(req, prepared.context, repository_id=repository_id),
                        token_info,
                        managed=prepared,
                        requested_size=requested_size,
                    )

            async def register(staged, created):
                await register_context_blob(
                    store, token_info, project, staged.blob_digest, staged.size_bytes, created=created
                )

            staged = await stage_git_context(req, **options, register=register)
        except devcontainer.DevcontainerError as exc:
            raise HTTPException(exc.status, exc.detail) from None
        except GitStagingUnavailable:
            raise HTTPException(status_code=503, detail="git builds are not enabled on this Hub") from None
        except GitSourceError as exc:
            if exc.code in ("busy", "git-version"):
                raise HTTPException(status_code=503, detail=str(exc)) from None
            if import_devcontainer:
                if exc.code == "revision":
                    _refuse_devcontainer(
                        "devcontainer_conflict", "", "Fetched commit did not match the requested pin", status=409
                    )
                if exc.code in ("size", "context"):
                    _refuse_devcontainer("devcontainer_limit", "", "Pinned checkout or context exceeds its limits")
                if exc.code == "symlink":
                    _refuse_devcontainer("devcontainer_invalid", "", "Pinned checkout contains an unsupported symlink")
            raise HTTPException(status_code=422, detail=f"git source rejected: {exc.code}") from None
        except ContextError as exc:
            if import_devcontainer:
                _refuse_devcontainer(
                    "devcontainer_invalid", "", "Pinned checkout cannot be packed with the selected ignore rules"
                )
            raise HTTPException(status_code=422, detail=f"build context rejected: {exc}") from None
        except HubStoreError:
            if import_devcontainer:
                _refuse_devcontainer("devcontainer_limit", "", "Build context exceeds its byte limit", status=413)
            raise HTTPException(status_code=422, detail="build context exceeds the byte limit") from None
    return await admit("dockerfile", _git_payload(req, staged), token_info, requested_size=requested_size)


@asynccontextmanager
async def locked_jobs():
    async with sql_mutex(_factory_or_503(), IMAGE_MUTEX) as session:
        yield session


def deadline(job):
    value = job.lease_expires_at
    return value.replace(tzinfo=UTC) if value and value.tzinfo is None else value


def expire(job):
    if job.status == "building" and (deadline(job) is None or deadline(job) <= now()):
        job.status, job.error_code, job.completed_at = "error", "worker_interrupted", now()


async def owned(session, job_id, lease, *, live=False):
    job = await session.get(PalimpsestHubImageJob, job_id, with_for_update=True)
    if job is None:
        raise HTTPException(status_code=404, detail="image job not found")
    if not job.lease_owner or not hmac.compare_digest(job.lease_owner.encode(), lease.encode()):
        raise HTTPException(status_code=409, detail="image lease does not match")
    expire(job)
    if job.status == "error":
        await session.commit()
    if live and job.status != "building":
        raise HTTPException(status_code=409, detail="image attempt is not active")
    if live:
        bound_source_policy(job.request_json, get_settings())
    return job


async def context_for(session, job):
    if not job.context_digest:
        return None
    if linked_git_provenance(job) or "devcontainer" in job.request_json:
        context = await session.get(GitContext, job.id)
        if (
            context is None
            or context.released_at is not None
            or context.project_id != job.project_id
            or context.created_by != job.created_by
            or context.digest != job.context_digest
        ):
            raise HTTPException(status_code=409, detail="build context unavailable")
        return {"digest": context.digest, "size_bytes": context.size_bytes}
    context = await session.get(
        PalimpsestHubBuildContext,
        {"project_id": job.project_id, "digest": job.context_digest, "created_by": job.created_by},
    )
    if context is None or context.project_id != job.project_id or context.created_by != job.created_by:
        raise HTTPException(status_code=409, detail="build context unavailable")
    return {"digest": context.digest, "size_bytes": context.size_bytes}


async def demand():
    """Aggregate both queues for the build-worker scaler, after retrying a few unknown sizes."""
    enabled = get_settings().palimpsest_hub_build_capacity_scheduling
    image, recipe, size = PalimpsestHubImageJob, PalimpsestHubBuild, PalimpsestHubImageJobSize
    if enabled:
        async with _factory_or_503()() as session:
            unknown = (
                await session.scalars(
                    select(image.id)
                    .outerjoin(size, size.job_id == image.id)
                    .where(
                        image.status == "queued",
                        or_(
                            size.job_id.is_(None),
                            (size.measured == "unknown")
                            & (size.checked_at <= now() - timedelta(seconds=REMEASURE_SECONDS)),
                        ),
                    )
                    .order_by(image.created_at, image.id)
                    .limit(build_size.LOOKUPS)
                )
            ).all()
        await asyncio.gather(*(measure_size(job_id) for job_id in unknown))
        images = select(
            image.status.label("status"),
            image.created_at.label("created"),
            image.completed_at.label("finished"),
            case((size.size_class == "small", 1), else_=0).label("small"),
        ).outerjoin(size, size.job_id == image.id)
    else:
        images = select(
            image.status.label("status"),
            image.created_at.label("created"),
            image.completed_at.label("finished"),
            literal(0).label("small"),
        )
    # Recipe builds have no reliable size bound; count them as large.
    rows = union_all(images, select(recipe.status, recipe.created_at, recipe.completed_at, literal(0))).subquery()
    small = (rows.c.status == "queued") & (rows.c.small == 1)
    large = (rows.c.status == "queued") & (rows.c.small == 0)
    async with _factory_or_503()() as session:
        queued_small, queued_large, running, oldest, finished = (
            await session.execute(
                select(
                    func.count(case((small, 1))),
                    func.count(case((large, 1))),
                    func.count(case((rows.c.status == "building", 1))),
                    func.min(case((large, rows.c.created))),
                    func.max(case((rows.c.small == 0, rows.c.finished))),
                )
            )
        ).one()
    snapshot = now()

    def age(value):
        return None if value is None else max(0, int((snapshot - value.replace(tzinfo=UTC)).total_seconds()))

    return {
        "capacity_scheduling": enabled,
        "queued_small": queued_small,
        "queued_large": queued_large,
        "running": running,
        "oldest_queued_large_seconds": age(oldest),
        "latest_finished_large_seconds": age(finished),
    }


async def claim(channel: str, sequence: int, *, recover: bool = False, capacity: str = ""):
    settings = get_settings()
    async with locked_jobs() as session:
        cursor, settled = await claim_recovery.prepare(session, "image", channel, sequence)
        if recover or settled:
            await session.commit()
            return claim_recovery.settlement(cursor) if recover else cursor.result_json
        active = (
            await session.scalars(
                select(PalimpsestHubImageJob).where(PalimpsestHubImageJob.status == "building").with_for_update()
            )
        ).all()
        for job in active:
            expire(job)
        if any(job.status == "building" for job in active):
            await session.commit()
            return None
        jobs = (
            await session.scalars(
                select(PalimpsestHubImageJob)
                .where(PalimpsestHubImageJob.status == "queued")
                .order_by(PalimpsestHubImageJob.created_at, PalimpsestHubImageJob.id)
                .with_for_update()
            )
        ).all()
        if capacity == "small" and settings.palimpsest_hub_build_capacity_scheduling:
            size = PalimpsestHubImageJobSize
            fitting = set(
                await session.scalars(
                    select(size.job_id)
                    .where(size.job_id.in_([job.id for job in jobs]), size.size_class == "small")
                    .with_for_update()
                )
            )
            jobs = [job for job in jobs if job.id in fitting]
        for job in jobs:
            if not _has_publication_declarations(job):
                job.status, job.error_code, job.completed_at = "error", "publication_metadata_required", now()
                continue
            try:
                if compute_config_digest({"kind": job.kind, **job.request_json}) != job.request_digest:
                    raise HTTPException(status_code=409)
                if job.request_json.get("visibility", LEGACY_JOB_VISIBILITY) != job.visibility:
                    raise HTTPException(status_code=409)
                policy = bound_source_policy(job.request_json, settings)
                admit_sources(job.kind, job.request_json, policy, settings.palimpsest_hub_registry_hosts)
                context = await context_for(session, job)
                if context and not _store_or_503().exists(context["digest"]):
                    raise HTTPException(status_code=409)
            except HTTPException:
                job.status, job.error_code, job.completed_at = "error", "build_failed", now()
                continue
            job.status, job.started_at, job.lease_owner = "building", now(), str(uuid4())
            timeout = min(3600, settings.palimpsest_hub_build_timeout_seconds)
            job.lease_expires_at = job.started_at + timedelta(seconds=timeout)
            result = {
                "id": job.id,
                "kind": job.kind,
                "name": job.name,
                "platform": job.request_json["platform"],
                "request": {
                    key: value
                    for key, value in job.request_json.items()
                    if key
                    not in ("request_id", "name", "platform", "source_policy", "source_policy_digest", "devcontainer")
                    and not (key == "git" and (linked_git_provenance(job) or "devcontainer" in job.request_json))
                },
                **({"reject_devcontainer_metadata": True} if "devcontainer" in job.request_json else {}),
                "context": context,
                "source_policy": policy.to_dict(),
                "source_policy_digest": policy.digest,
                "lease": job.lease_owner,
                "deadline": deadline(job).isoformat(),
                "timeout_seconds": max(1, math.ceil((deadline(job) - now()).total_seconds())),
                "max_output_bytes": settings.palimpsest_hub_max_blob_bytes,
            }
            cursor.result_json = result
            await session.commit()
            return result
        await session.commit()
        return None


async def worker_status(job_id, lease):
    store = _store_or_503()
    async with (
        _locked_file(store, lambda: store.acquire_package_lock("image-output:" + job_id, blocking=False)),
        locked_jobs() as session,
    ):
        job = await owned(session, job_id, lease)
        await session.commit()
        return job


async def publication_intent(job_id, lease, descriptor):
    """Bind a result without publishing; exact retries do not extend the lease."""
    store = _store_or_503()
    if sum(item["size_bytes"] for item in descriptor["layers"]) > get_settings().palimpsest_hub_max_blob_bytes:
        raise HTTPException(status_code=413, detail="image output stack exceeds byte limit")
    async with (
        _locked_file(store, lambda: store.acquire_package_lock("image-output:" + job_id, blocking=False)),
        locked_jobs() as session,
    ):
        job = await owned(session, job_id, lease)
        require_result_policy(job, descriptor)
        if job.result_json is not None and job.result_json != descriptor:
            raise HTTPException(status_code=409, detail="image publication descriptor conflicts")
        if job.status != "complete":
            await owned(session, job_id, lease, live=True)
            expected = {item["digest"]: item["size_bytes"] for item in descriptor["layers"]}
            if any(expected.get(item["digest"]) != item["size_bytes"] for item in job.staged_outputs):
                raise HTTPException(status_code=409, detail="publication intent conflicts with staged output")
            job.result_json = descriptor
            await session.commit()
        return job


async def download_context(job_id, lease, digest):
    store = _store_or_503()
    async with _locked_blob(store, digest):
        async with locked_jobs() as session:
            job = await owned(session, job_id, lease, live=True)
            if job.context_digest != digest:
                raise HTTPException(status_code=404, detail="image job input not found")
            context = await context_for(session, job)
            size, expiry = context["size_bytes"], deadline(job)
        try:
            verified = await _run_blocking(store.inspect_file, store.blob_path(digest), max_bytes=size)
        except HubStoreError:
            raise HTTPException(status_code=409, detail="build context bytes unavailable") from None
        if verified.blob_digest != digest or verified.size_bytes != size:
            raise HTTPException(status_code=409, detail="build context bytes changed")
        async with locked_jobs() as session:
            await owned(session, job_id, lease, live=True)
        handle = store.open_read(digest)

    async def chunks():
        try:
            remaining = size
            while remaining:
                if now() >= expiry:
                    raise RuntimeError("image input deadline expired")
                chunk = await _run_blocking(handle.read, min(1024 * 1024, remaining))
                if not chunk:
                    raise RuntimeError("image input truncated")
                remaining -= len(chunk)
                yield chunk
        finally:
            handle.close()

    return StreamingResponse(
        chunks(), media_type="application/x-tar", headers={"Content-Length": str(size), "X-Content-SHA256": digest}
    )


async def stage_output(job_id, lease, request: Request, digest, size):
    store = _store_or_503()
    async with _locked_file(store, lambda: store.acquire_package_lock("image-output:" + job_id, blocking=False)):
        async with locked_jobs() as session:
            job = await owned(session, job_id, lease)
            if job.status == "complete":
                if {"digest": digest, "size_bytes": size} not in job.result_json["layers"]:
                    raise HTTPException(status_code=409, detail="completed output conflicts")
                expiry = now() + timedelta(seconds=60)
            else:
                job = await owned(session, job_id, lease, live=True)
                if "devcontainer" in job.request_json and job.result_json is None:
                    raise HTTPException(409, "Managed image output requires verified publication intent")
                entries = job.staged_outputs
                if (
                    job.result_json is not None
                    and {"digest": digest, "size_bytes": size} not in job.result_json["layers"]
                ):
                    raise HTTPException(status_code=409, detail="image output differs from publication intent")
                old = next((item for item in entries if item["digest"] == digest), None)
                if old and old["size_bytes"] != size:
                    raise HTTPException(status_code=409, detail="staged output descriptor conflicts")
                if not old and (
                    len(entries) >= 128
                    or sum(item["size_bytes"] for item in entries) + size > get_settings().palimpsest_hub_max_blob_bytes
                ):
                    raise HTTPException(status_code=413, detail="image output set exceeds byte limit")
                expiry = deadline(job)
        async with (
            _receive(store, request, digest, size, expiry) as (path, verified),
            _locked_blob(store, digest),
            locked_jobs() as session,
        ):
            job = await owned(session, job_id, lease)
            if job.status == "complete":
                if {"digest": digest, "size_bytes": size} not in job.result_json["layers"]:
                    raise HTTPException(status_code=409, detail="completed output conflicts")
                return job
            job = await owned(session, job_id, lease, live=True)
            created = await _run_blocking(store.publish_verified, path, verified)
            commit_started = False
            try:
                job = await owned(session, job_id, lease, live=True)
                if not any(item["digest"] == digest for item in job.staged_outputs):
                    job.staged_outputs = [
                        *job.staged_outputs,
                        {"digest": digest, "size_bytes": size, "blob_md5": verified.blob_md5},
                    ]
                await retain_blob(session, digest, "image-job", job.id)
                commit_started = True
                await session.commit()
            except BaseException:
                if not commit_started:
                    await session.rollback()
                    if created:
                        await _discard_unregistered_blob(store, _factory_or_503(), digest)
                raise
            return job


async def complete(job_id, lease, descriptor):
    store = _store_or_503()
    layers = descriptor["layers"]
    digests = [item["digest"] for item in layers]
    if sum(item["size_bytes"] for item in layers) > get_settings().palimpsest_hub_max_blob_bytes:
        raise HTTPException(status_code=413, detail="image output stack exceeds byte limit")
    async with (
        _locked_file(store, lambda: store.acquire_package_lock("image-output:" + job_id, blocking=False)),
        _locked_blobs(store, digests),
        locked_jobs() as session,
    ):
        job = await owned(session, job_id, lease)
        if not _has_publication_declarations(job):
            raise HTTPException(status_code=409, detail="image publication requires proven creator and OS declarations")
        if job.visibility != job.request_json.get("visibility", LEGACY_JOB_VISIBILITY) or (
            compute_config_digest({"kind": job.kind, **job.request_json}) != job.request_digest
        ):
            raise HTTPException(status_code=409, detail="image publication visibility or request binding changed")
        if job.status == "complete":
            if job.result_json != descriptor:
                raise HTTPException(status_code=409, detail="completed image descriptor conflicts")
            return job
        job = await owned(session, job_id, lease, live=True)
        require_result_policy(job, descriptor)
        if job.result_json is not None and job.result_json != descriptor:
            raise HTTPException(status_code=409, detail="image publication descriptor conflicts")
        stages = {item["digest"]: item for item in job.staged_outputs}
        if set(stages) != set(digests) or any(
            stages[item["digest"]]["size_bytes"] != item["size_bytes"] for item in layers
        ):
            raise HTTPException(status_code=409, detail="complete descriptor does not match staged outputs")
        from palimpsest_hub.services.image_quota import QUOTA_ERROR_CODES
        from palimpsest_hub.services.published_images import normalized, register_image

        canonical = descriptor["manifest"]
        canonical = normalized(canonical)
        if (
            canonical["os_family"] != job.request_json["os_family"]
            or canonical["os_version"] != job.request_json["os_version"]
            or canonical["mode"] != "oci-root"
            or canonical["platform"] != job.request_json.get("platform", "linux/amd64")
            or canonical["source"]["kind"] != ("registry" if job.kind == "registry" else "local")
            or canonical["metadata"] != job.request_json.get("metadata", {})
            or canonical["runtime"] != descriptor["runtime"]
            or [{key: item[key] for key in ("digest", "size_bytes")} for item in canonical["layers"]] != layers
            or any(canonical["source"].get(key) != value for key, value in descriptor["source"].items())
        ):
            raise HTTPException(status_code=409, detail="image manifest contradicts admitted output")
        try:
            await register_image(
                session,
                store,
                {"project_id": job.project_id, "user_id": job.created_by},
                job.request_id,
                job.name,
                canonical,
                image_id=job.id,
                visibility=job.visibility,
                managed_devcontainer="devcontainer" in job.request_json,
            )
        except HTTPException as exc:
            code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
            if code not in QUOTA_ERROR_CODES:
                raise
            quota_code = code
            # Discard every pending registration; the output locks above stay held.
            await session.rollback()
        else:
            quota_code = None
        if quota_code is not None:
            # A tenant quota is a definite job outcome. Answering with the terminal
            # error receipt lets the worker settle instead of halting as uncertain.
            async with locked_jobs() as fresh:
                job = await owned(fresh, job_id, lease)
                if job.status == "building":
                    job.status, job.error_code, job.completed_at = "error", quota_code, now()
                await fresh.commit()
                return job
        # Disk verification and SQL flush must not extend the immutable execution lease.
        await session.flush()
        if now() >= deadline(job):
            # Roll back ALL pending layer registrations; the next lease-status
            # transaction records expiry without committing a partial output set.
            raise HTTPException(status_code=409, detail="image attempt deadline expired")
        job.output_digests, job.result_json = digests, descriptor
        job.status, job.completed_at = "complete", now()
        await session.commit()
        return job


async def fail(job_id, lease, error_code):
    async with locked_jobs() as session:
        job = await owned(session, job_id, lease)
        if error_code == "devcontainer_image_metadata" and not (
            job.kind == "dockerfile"
            and "devcontainer" in job.request_json
            and not job.staged_outputs
            and job.result_json is None
        ):
            raise HTTPException(409, "Metadata refusal requires an unstaged managed devcontainer build")
        if job.status == "building":
            job.status, job.error_code, job.completed_at = "error", error_code, now()
        await session.commit()
        return job


# Images that are only an import or build result. Migration, extension, composition and
# managed devcontainer publications carry their own ledgers and stay undeletable here.
DELETABLE_IMAGE_KINDS = frozenset({"ordinary", "legacy"})


async def _remove_image(session, image) -> None:
    """Remove one unreferenced publication's metadata; the caller holds the image mutex and has checked ownership."""
    from sqlalchemy import delete

    from palimpsest_hub.image_models import PalimpsestHubImageMembership, PalimpsestHubImageSourceBlob
    from palimpsest_hub.migration_models import (
        CompositionAudit,
        CompositionRecord,
        ImageOrigin,
        MigrationAudit,
        MigrationRecord,
    )
    from palimpsest_hub.models import RuntimeBlobReference
    from palimpsest_hub.native_models import PalimpsestNativeInstance

    origin = await session.get(ImageOrigin, image.id)
    if origin is None or origin.kind not in DELETABLE_IMAGE_KINDS:
        raise HTTPException(status_code=409, detail="managed images cannot be deleted")
    for column in (
        ImageOrigin.base_id,
        PalimpsestNativeInstance.image_id,
        MigrationRecord.image_id,
        MigrationAudit.image_id,
        CompositionRecord.image_id,
        CompositionAudit.image_id,
    ):
        if await session.scalar(select(column).where(column == image.id).limit(1)) is not None:
            raise HTTPException(status_code=409, detail="image is referenced by another resource")
    for model in (PalimpsestHubImageMembership, PalimpsestHubImageSourceBlob):
        await session.execute(delete(model).where(model.image_id == image.id))
    await session.execute(delete(ImageOrigin).where(ImageOrigin.image_id == image.id))
    await session.execute(
        delete(RuntimeBlobReference).where(
            RuntimeBlobReference.resource_kind == "published-image",
            RuntimeBlobReference.resource_id == image.id,
        )
    )
    await session.delete(image)


async def delete_job(job_id: str, token_info) -> None:
    """Remove an owner's terminal image job and the image it published.

    Only metadata goes. Payload bytes, physical layer rows and logical layer nodes stay,
    because other images, instances or projects may hold the same bytes; reclaiming
    storage is a separate operator concern.
    """
    from sqlalchemy import delete

    from palimpsest_hub.devcontainer_volume_models import VolumeLaunch
    from palimpsest_hub.image_models import PalimpsestHubPublishedImage
    from palimpsest_hub.instance_models import PalimpsestHubInstance
    from palimpsest_hub.models import PalimpsestWorkerLease, RuntimeBlobReference

    project = package_target_project_id(token_info)
    # Match instance admission's blob-before-SQL order even on first launch,
    # when the project mutex row may not exist yet.
    async with _factory_or_503()() as lookup:
        candidate = await lookup.get(PalimpsestHubImageJob, job_id)
        if candidate is None or candidate.project_id != project or candidate.created_by != token_info["user_id"]:
            raise HTTPException(404, "image job not found")
        if candidate.status not in ("complete", "error"):
            raise HTTPException(409, "image job is still running")
        digests = list(candidate.output_digests)
        if candidate.context_digest:
            digests.append(candidate.context_digest)
    async with _locked_blobs(_store_or_503(), digests), locked_jobs() as session:
        job = await session.get(PalimpsestHubImageJob, job_id, with_for_update=True)
        if job is None or job.project_id != project or job.created_by != token_info["user_id"]:
            raise HTTPException(status_code=404, detail="image job not found")
        await fresh_writer(token_info)
        if await session.get(GitContext, job.id) is not None:
            raise HTTPException(409, "image job retains a managed Git context")
        if job.status not in ("complete", "error"):
            raise HTTPException(status_code=409, detail="image job is still running")
        # Instance admission holds this project row while it binds a job; waiting for it
        # means a launch either commits before the check below or no longer finds the job.
        await session.get(PalimpsestWorkerLease, "build-api:instance-project:" + project, with_for_update=True)
        launched = select(PalimpsestHubInstance.id).where(
            PalimpsestHubInstance.status != "deleted",
            (PalimpsestHubInstance.spec_json["image_job_id"].as_string() == job.id)
            | (PalimpsestHubInstance.spec_json["published_image_id"].as_string() == job.id),
        )
        if (
            await session.scalar(launched.limit(1)) is not None
            or await session.scalar(select(VolumeLaunch.id).where(VolumeLaunch.job_id == job.id).limit(1)) is not None
        ):
            raise HTTPException(status_code=409, detail="image job is used by an instance")
        image = await session.get(PalimpsestHubPublishedImage, job.id, with_for_update=True)
        if image is not None:
            if (image.created_by, image.project_id, image.request_id) != (job.created_by, project, job.request_id):
                raise HTTPException(409, "image ownership or request binding differs")
            await _remove_image(session, image)
        await session.execute(
            delete(RuntimeBlobReference).where(
                RuntimeBlobReference.resource_kind == "image-job", RuntimeBlobReference.resource_id == job.id
            )
        )
        if get_settings().palimpsest_hub_build_capacity_scheduling:
            await session.execute(delete(PalimpsestHubImageJobSize).where(PalimpsestHubImageJobSize.job_id == job.id))
        await session.delete(job)
        await session.commit()


async def delete_published_image(image_id: str, token_info) -> None:
    """Remove an image its creator published directly, i.e. one without an image job.

    The rules are those of `delete_job`: metadata only, creator and project must match, and an
    image another resource refers to stays. Instances never select such an image by its id (they
    name a job or layer digests), and the layer rows and bytes they use are kept.
    """
    from palimpsest_hub.image_models import (
        PalimpsestHubImageMembership,
        PalimpsestHubImageSourceBlob,
        PalimpsestHubPublishedImage,
    )
    from palimpsest_hub.instance_models import PalimpsestHubInstance

    project = package_target_project_id(token_info)

    def owned_image(row):
        # One answer for absent and foreign rows: the id of someone else's private image is not confirmed.
        if (
            row is None
            or row.project_id != project
            or row.created_by is None
            or row.created_by != token_info["user_id"]
        ):
            raise HTTPException(404, "published image not found")
        return row

    async with _factory_or_503()() as lookup:
        owned_image(await lookup.get(PalimpsestHubPublishedImage, image_id))
        digests = set()
        for model in (PalimpsestHubImageMembership, PalimpsestHubImageSourceBlob):
            digests.update((await lookup.scalars(select(model.blob_digest).where(model.image_id == image_id))).all())
    async with _locked_blobs(_store_or_503(), sorted(digests)), locked_jobs() as session:
        image = owned_image(await session.get(PalimpsestHubPublishedImage, image_id, with_for_update=True))
        await fresh_writer(token_info)
        if await session.get(PalimpsestHubImageJob, image_id) is not None:
            raise HTTPException(409, "image belongs to an image job; delete the image job")
        launched = select(PalimpsestHubInstance.id).where(
            PalimpsestHubInstance.status != "deleted",
            PalimpsestHubInstance.spec_json["published_image_id"].as_string() == image_id,
        )
        if await session.scalar(launched.limit(1)) is not None:
            raise HTTPException(409, "image is used by an instance")
        await _remove_image(session, image)
        await session.commit()
