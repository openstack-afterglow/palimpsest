"""Verify private image-job custody and refuse unqualified managed runtime admission."""

from fastapi import HTTPException
from palimpsest_local.hub_volume_selectors import VolumeSelectorError, check_selector_limits

from palimpsest_hub.auth import package_target_project_id
from palimpsest_hub.config import get_settings
from palimpsest_hub.image_models import PalimpsestHubImageJob
from palimpsest_hub.migration_models import ImageOrigin
from palimpsest_hub.services import devcontainer
from palimpsest_hub.services.digest import compute_config_digest


def refuse(code, message, *, status=422):
    error = devcontainer.DevcontainerError([devcontainer.Diagnostic(code, "", message)], status=status)
    raise HTTPException(error.status, error.detail)


def refuse_selector(error):
    if error.code == "devcontainer_policy_denied":
        refuse(error.code, str(error), status=error.status)
    raise HTTPException(error.status, {"code": error.code, "message": str(error)})


def refuse_runtime_unavailable():
    refuse(
        "devcontainer_runtime_unavailable",
        "No qualified confined managed SSH and console runtime is configured",
        status=409,
    )


def is_managed(job):
    return job is not None and "devcontainer" in (job.request_json or {})


async def guard_runtime(
    session, image_id, manifest_digest, actor, *, request=None, job=None, settings=None, resume=False
):
    if image_id is None:
        return
    origin = await session.get(ImageOrigin, image_id)
    if job is None:
        job = await session.get(PalimpsestHubImageJob, image_id)
    managed = is_managed(job)
    marked = origin is not None and origin.kind == "devcontainer"
    if not (managed or marked):
        return
    from palimpsest_local.image_manifest import manifest_digest as digest_manifest

    result = (job.result_json or {}) if managed else {}
    if not (
        managed
        and marked
        and job.id == image_id
        and job.status == "complete"
        and job.kind == "dockerfile"
        and job.project_id == package_target_project_id(actor)
        and job.created_by == actor["user_id"]
        and job.visibility == "private"
        and job.request_digest == compute_config_digest({"kind": job.kind, **job.request_json})
        and origin.manifest_digest == manifest_digest
        and isinstance(result.get("manifest"), dict)
        and digest_manifest(result["manifest"]) == manifest_digest
        and [layer["digest"] for layer in result["manifest"]["layers"]] == job.output_digests
        and result.get("devcontainer_config_verified")
        and result["devcontainer_config_verified"] == result.get("source", {}).get("config_digest")
    ):
        refuse("devcontainer_binding_invalid", "Managed image publication binding is missing or changed", status=409)
    if resume:
        refuse_runtime_unavailable()
    if request is None or request.get("source_instance_id") or request.get("image_job_id") != job.id:
        refuse(
            "devcontainer_policy_denied", "Managed publications require their exact image job and a fresh dev instance"
        )
    if request.get("lifecycle") != "dev" or request.get("restart") not in (None, "no") or request.get("gpu_profile"):
        refuse("devcontainer_policy_denied", "Managed publications require a CPU dev instance with restart disabled")
    receipt = job.request_json["devcontainer"]
    version = receipt.get("version")
    enabled = (
        version == devcontainer.VOLUME_POLICY_VERSION
        and (get_settings() if settings is None else settings).palimpsest_hub_devcontainer_volume_policy_enabled
    )
    if not devcontainer.mount_policy_enabled(version, enabled):
        refuse("devcontainer_policy_denied", "Managed devcontainer policy version is not supported")
    profile = receipt.get("profile")
    if (
        not isinstance(profile, dict)
        or version == devcontainer.POLICY_VERSION
        and "mounts" in profile
        or devcontainer.profile_digest(version, profile) != receipt.get("profile_digest")
    ):
        refuse("devcontainer_binding_invalid", "Managed profile binding is missing or changed", status=409)
    from palimpsest_hub.services.instances import validate_runtime

    try:
        projected = devcontainer.project(profile, validate_runtime(result["runtime"]))
    except devcontainer.DevcontainerError as exc:
        raise HTTPException(exc.status, exc.detail) from None
    mounts = profile.get("mounts", [])
    if any(not devcontainer.mount_target_allowed(mount["target"], projected.workspace) for mount in mounts):
        refuse("devcontainer_policy_denied", "A volume mount cannot cover the managed workspace")
    try:
        check_selector_limits(request.get("volumes", {}), {mount["source"] for mount in mounts})
    except VolumeSelectorError as exc:
        refuse_selector(exc)
    refuse_runtime_unavailable()
