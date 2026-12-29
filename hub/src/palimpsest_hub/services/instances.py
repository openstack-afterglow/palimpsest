"""Immediate original-caller OpenStack effects behind durable, non-replayed intents."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import re
import secrets
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from palimpsest_local.hub_volume_selectors import VolumeSelectorError
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError

from palimpsest_hub.auth import package_target_project_id
from palimpsest_hub.config import InstanceGpuProfile, Settings
from palimpsest_hub.instance_models import PalimpsestHubInstance
from palimpsest_hub.models import PalimpsestWorkerLease, exact_identity
from palimpsest_hub.services import instance_oci_root as oci_root
from palimpsest_hub.services import preflight
from palimpsest_hub.services.blob_references import retain_blob
from palimpsest_hub.services.devcontainer_binding import guard_runtime, is_managed, refuse_selector
from palimpsest_hub.services.hub_store import MEDIA_TYPE_LAYER_SQUASHFS
from palimpsest_hub.services.instance_bootstrap import render_bootstrap
from palimpsest_hub.services.instance_cluster_runtime import (
    cluster_snapshot,
    qualified_cluster,
    require_cluster_source,
    server_address,
)
from palimpsest_hub.services.worker_leases import MutexBusy, mutex_timeout, run_blocking, sql_mutex

MARKER = "palimpsest_instance_id"
INSTANCE_MUTEX_WAIT_SECONDS = 2
REFENCE_ATTEMPTS = 3
REFENCE_WAIT_SECONDS = 15
INSTANCE_LIFECYCLE_RETRY_SECONDS = 10


def value(resource, name, default=None):
    return resource.get(name, default) if isinstance(resource, dict) else getattr(resource, name, default)


def aware(stamp):
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def request_project(actor, conn):
    project = package_target_project_id(actor)
    if not project or actor.get("project_id") != project or getattr(conn, "_afterglow_project_id", None) != project:
        raise HTTPException(403, "Instance effects require the exact original caller project")
    if getattr(conn, "_afterglow_user_id", None) != actor.get("user_id"):
        raise HTTPException(403, "Instance effects require the exact original caller subject")
    return project


async def _fresh_subject(actor, conn):
    from palimpsest_hub.auth import (
        get_package_member_info,
        revalidate_package_admin,
        validate_token,
    )

    if actor.get("is_package_system_admin"):
        current = await revalidate_package_admin(actor)
    else:
        original = await asyncio.to_thread(validate_token, actor["token"], actor["project_id"])
        if original.get("user_id") != actor.get("user_id") or original.get("project_id") != actor.get("project_id"):
            raise HTTPException(403, "Instance original subject or scope changed")
        current = await get_package_member_info(token_info=original)
    if current["user_id"] != actor["user_id"] or package_target_project_id(current) != package_target_project_id(actor):
        raise HTTPException(403, "Instance authority changed")
    request_project(current, conn)
    return current


async def fresh_writer(actor, conn):
    from palimpsest_hub.api.hub import _legacy_writer

    current = await _fresh_subject(actor, conn)
    return await _legacy_writer(current)


def require_instance_control(actor, row):
    if package_target_project_id(actor) != row.project_id:
        raise HTTPException(403, "Instance management requires the exact project")
    actions = actor.get("package_actions", ())
    if "packages:manage" in actions:
        return
    if "packages:manage_own" in actions and actor.get("user_id") == row.created_by:
        return
    raise HTTPException(403, "Instance management or exact creator cleanup authority required")


async def fresh_instance_controller(actor, conn, row):
    current = await _fresh_subject(actor, conn)
    require_instance_control(current, row)
    return current


async def _published_layers(session, spec, actor):
    """Authorize the sealed image, not a project-wide grant on deduplicated bytes."""
    identity = spec.get("published_image_id")
    if identity is None:
        return None
    from palimpsest_hub.image_models import PalimpsestHubPublishedImage
    from palimpsest_hub.services.published_images import image_readable, image_value

    row = await session.get(PalimpsestHubPublishedImage, identity)
    if row is None or not image_readable(row, actor):
        raise HTTPException(404, "Published instance image not found")
    published = await image_value(session, row, internal=True)
    metadata = published["manifest"]["source"].get("metadata")
    if isinstance(metadata, dict) and "composition" in metadata:
        raise HTTPException(422, "Managed compositions require the native instance lane")
    if (
        spec.get("published_manifest_digest") not in (None, published["manifest_digest"])
        or [layer["digest"] for layer in published["manifest"]["layers"]] != spec["layer_digests"]
    ):
        raise HTTPException(409, "Published instance image binding changed")
    return published


async def _runtime_layer(session, digest, actor, published):
    from palimpsest_hub.api.hub import _load_visible
    from palimpsest_hub.models import PalimpsestHubLayer

    if published is None:
        return await _load_visible(session, digest, actor)
    item = next((layer for layer in published["manifest"]["layers"] if layer["digest"] == digest), None)
    if item is None:
        return await _load_visible(session, digest, actor)  # A separately authorized conventional boot base.
    row = await session.scalar(
        select(PalimpsestHubLayer).where(
            PalimpsestHubLayer.blob_digest == digest,
        )
    )
    if row is None or row.size_bytes != item["size_bytes"]:
        raise HTTPException(409, "Published instance payload binding changed")
    return row


async def payload_authority(actor, conn, session=None, spec=None):
    from palimpsest_hub.api.hub import _legacy_download

    current = await fresh_writer(actor, conn)
    await _legacy_download(current)
    if session is not None:
        published = await _published_layers(session, spec, current)
        if published is not None:
            await guard_runtime(session, published["id"], published["manifest_digest"], current)
        for digest in dict.fromkeys(
            [*spec["layer_digests"], *([spec["base_image_digest"]] if spec["base_image_digest"] else [])]
        ):
            await _runtime_layer(session, digest, current, published)
    return current


def restart_policy(spec) -> str:
    """The caller's choice, else unless-stopped for a plain service instance with a readiness probe.

    A row created before the option existed has no `restart` key and its guest never restarts.
    """
    if "restart" not in spec:
        return "no"
    chosen = spec["restart"]
    if chosen in ("no", "unless-stopped"):
        return chosen
    plain_service = (
        spec.get("lifecycle", "service") == "service"
        and bool(spec.get("readiness_argv"))
        and spec.get("gpu") is None
        and spec.get("cluster") is None
    )
    return "unless-stopped" if plain_service else "no"


def restart_projection(row):
    status = row.spec_json.get("restart_status") or {}
    return {
        "policy": restart_policy(row.spec_json),
        "restarts": status.get("restarts", 0),
        "last_exit_code": status.get("last_exit_code"),
        "state": status.get("state"),
        "recorded_at": status.get("recorded_at"),
    }


def projection(row):
    return {
        "restart": restart_projection(row),
        "id": row.id,
        "request_id": row.request_id,
        "name": row.name,
        "status": row.status,
        "server_id": row.server_id,
        "provider_status": row.provider_status,
        "provider_phase": provider_phase(row),
        "server_create_attempted": server_create_attempted(row),
        "layer_digests": row.spec_json["layer_digests"],
        "source_instance_id": row.source_instance_id,
        "image_job_id": row.spec_json.get("image_job_id"),
        "boot_volume_id": row.boot_volume_id,
        "mode": row.spec_json["mode"],
        # How the guest runs the stack; `mode` above stays layer provenance. Absent means oci-chroot.
        "runtime_mode": oci_root.projected(row.spec_json),
        "lifecycle": row.spec_json.get("lifecycle", "service"),
        "key_name": row.spec_json.get("key_name"),
        "gpu_profile": row.spec_json.get("gpu_profile"),
        "gpu": row.spec_json.get("gpu"),
        "cluster": (
            {key: item for key, item in row.spec_json["cluster"].items() if key != "qualification"}
            if row.spec_json.get("cluster")
            else None
        ),
        "provenance": row.spec_json.get("provenance"),
        "writable_gib": row.spec_json["writable_gib"],
        "writable_storage": (
            oci_root.WRITABLE_STORAGE
            if oci_root.projected(row.spec_json) == oci_root.OCI_ROOT
            else "guest-private boot-disk ext4 loop filesystem"
        ),
        "result": row.result_json,
        # The latest restore report of a resumed dev guest; `result` stays the sealed first result.
        "resume_result": row.spec_json.get("resume_result"),
        "error_code": row.error_code,
        "readiness_semantics": "point-in-time execution/probe proof, not ongoing health",
        "result_recorded_at": aware(row.result_recorded_at).isoformat() if row.result_recorded_at else None,
        "created_at": aware(row.created_at).isoformat(),
        "updated_at": aware(row.updated_at).isoformat(),
    }


async def owned(session, instance_id, project, user_id=None):
    row = await session.get(PalimpsestHubInstance, instance_id)
    if (
        row is None
        or row.project_id != project
        or (row.spec_json.get("published_visibility") == "private" and row.created_by != user_id)
    ):
        raise HTTPException(404, "Instance not found")
    return row


@asynccontextmanager
async def mutation_mutex(factory, actor, conn, instance_id):
    """Bound owner admission, before any intent or provider effect can be applied."""
    project = request_project(actor, conn)
    admitted = False
    try:
        async with sql_mutex(
            factory, "build-api:instance:" + instance_id, wait_seconds=INSTANCE_MUTEX_WAIT_SECONDS
        ) as session:
            admitted = True
            yield session
    except MutexBusy:
        if admitted:
            # A timeout inside the admitted body is not "not applied": let the handler answer 503.
            raise
        # Preserve the same ownership boundary even when the protected transaction is busy.
        async with factory() as session:
            await owned(session, instance_id, project, actor["user_id"])
        raise HTTPException(
            409,
            "Another request is holding this instance (such as an automatic shelve, resume or status read); "
            "the request was not applied",
            headers={"Retry-After": str(INSTANCE_LIFECYCLE_RETRY_SECONDS)},
        ) from None


def qualified_gpu(spec, project, settings):
    identity = spec.get("gpu_profile")
    if identity is None:
        return None
    if oci_root.selected(spec):
        # The content-pinned guest of an oci-root GPU instance is its GPU carrier, not a base image.
        return oci_root.qualified_gpu(spec, project, settings)
    configured = settings.palimpsest_hub_instance_gpu_profiles.get(identity)
    if configured is None:
        raise HTTPException(422, "GPU profile is not operator-qualified")
    try:
        profile = InstanceGpuProfile.model_validate(
            configured.model_dump() if isinstance(configured, InstanceGpuProfile) else configured
        )
    except ValueError:
        raise HTTPException(422, "GPU profile qualification is invalid") from None
    if project not in profile.project_ids:
        raise HTTPException(403, "GPU profile is not qualified for the original caller project")
    if spec["mode"] != "oci-chroot" or spec["image_id"] != profile.image_id or spec["flavor_id"] != profile.flavor_id:
        raise HTTPException(422, "GPU profile requires its exact OCI guest image and flavor")
    qualification = settings.palimpsest_hub_instance_base_images.get(profile.image_id)
    if qualification is None:
        raise HTTPException(422, "GPU guest image requires exact operator-qualified content")
    try:
        Settings.qualified_base_images({profile.image_id: qualification})
    except (ValueError, TypeError, KeyError):
        raise HTTPException(422, "GPU guest content qualification is invalid") from None
    return {**profile.model_dump(exclude={"project_ids"}), "project_id": project, "base_image": dict(qualification)}


def gpu_flavor_qualified(gpu, extra):
    """The flavor declares the qualified PCI aliases, or a reduced form the operator listed."""
    declared = extra.get("pci_passthrough:alias")
    return declared is not None and declared in (gpu["pci_alias"], *gpu.get("pci_alias_alternatives", ()))


def provider_inputs(conn, spec, project, max_boot, base_images=None, gpu=None):
    """No allocation until every explicitly selected provider object is checked."""
    image = conn.image.get_image(spec["image_id"])
    if image is None or str(value(image, "status", "")).lower() != "active":
        raise HTTPException(422, "An active Glance base image is required")
    props = {**(value(image, "extra_properties", {}) or {}), **(value(image, "properties", {}) or {})}
    if value(image, "palimpsest_artifact_type", props.get("palimpsest_artifact_type")) == "external-layer-store":
        raise HTTPException(422, "A data-only external layer store is not a boot image")
    qualification = (base_images or {}).get(spec["image_id"])
    if qualification is not None:
        algorithm = value(image, "hash_algo") or value(image, "os_hash_algo")
        content = value(image, "hash_value") or value(image, "os_hash_value")
        if (algorithm, content) != (qualification["os_hash_algo"], qualification["os_hash_value"]):
            raise HTTPException(422, "Qualified base image content changed")
    if gpu is not None and (qualification is None or qualification != gpu["base_image"]):
        raise HTTPException(422, "GPU guest content qualification changed")
    arch = value(image, "architecture") or props.get("architecture")
    if arch is None and qualification:
        arch = qualification["architecture"]
    if arch not in ("x86_64", "amd64"):
        raise HTTPException(422, "Base image needs declared architecture or exact operator-qualified content")
    os_type = value(image, "os_type") or props.get("os_type")
    if os_type is None and qualification:
        os_type = qualification["os_type"]
    if os_type not in (None, "linux"):
        raise HTTPException(422, "Base image must be Linux")
    if value(image, "disk_format") not in ("qcow2", "raw") or value(image, "container_format", "bare") != "bare":
        raise HTTPException(422, "Base image must be a bootable raw or qcow2 cloud image")
    if spec["boot_gib"] > max_boot or spec["boot_gib"] < int(value(image, "min_disk", 0) or 0):
        raise HTTPException(422, "Boot volume size is outside configured or image limits")
    if int(value(image, "size", 0) or 0) > spec["boot_gib"] * 1024**3:
        raise HTTPException(422, "Boot volume is smaller than the base image")
    if oci_root.selected(spec):
        oci_root.require_carrier_size(spec, value(image, "disk_format"), int(value(image, "size", 0) or 0))
    if spec["writable_gib"] >= spec["boot_gib"]:
        raise HTTPException(422, "Writable filesystem capacity must be smaller than boot volume")
    if spec["mode"] == "application":
        base = props.get("palimpsest_digest") or value(image, "palimpsest_digest")
        if base != spec["base_image_digest"]:
            raise HTTPException(422, "Application layer base digest does not match Glance image provenance")
    flavor = conn.compute.get_flavor(spec["flavor_id"])
    if flavor is None or int(value(flavor, "ram", 0) or 0) < int(value(image, "min_ram", 0) or 0):
        raise HTTPException(422, "Flavor is unavailable or smaller than image minimum RAM")
    # A wrong key name would make Nova refuse the create after the boot volume exists.
    if spec.get("key_name") and conn.compute.find_keypair(spec["key_name"], ignore_missing=True) is None:
        raise HTTPException(422, "SSH key pair was not found for the caller")
    if value(flavor, "is_disabled") is True:
        raise HTTPException(422, "Flavor is disabled")
    public = value(flavor, "is_public")
    # Nova's public filter includes project grants; SDK omission means ALL.
    # os-flavor-access enumerates other tenants and requires admin policy.
    if public is not True and (
        public is not False
        or not any(
            value(item, "id") == spec["flavor_id"] for item in conn.compute.flavors(details=False, is_public=True)
        )
    ):
        raise HTTPException(403, "Flavor must be public or visible in the original caller's available flavors")
    fetched = conn.compute.fetch_flavor_extra_specs(flavor)
    extra = value(fetched, "extra_specs", {}) or {}
    if gpu is not None:
        if not gpu_flavor_qualified(gpu, extra):
            raise HTTPException(422, "GPU flavor must declare the exact qualified PCI aliases")
    elif extra.get("pci_passthrough:alias") or any(
        re.fullmatch(r"resources[A-Za-z0-9_-]*:.+", key) and "GPU" in key.upper() for key in extra
    ):
        raise HTTPException(422, "PCI/GPU flavors require an explicit operator-qualified GPU profile")
    network = conn.network.get_network(spec["network_id"])
    if network is None or value(network, "project_id") != project:
        raise HTTPException(403, "Network must belong to the exact caller project")
    groups = []
    for group_id in spec["security_group_ids"]:
        group = conn.network.get_security_group(group_id)
        if group is None or value(group, "project_id") != project:
            raise HTTPException(403, "Security groups must belong to the exact caller project")
        groups.append({"name": group_id})
    return groups


def validate_runtime(runtime):
    if not isinstance(runtime, dict) or set(runtime) != {"entrypoint", "cmd", "env", "working_dir", "user"}:
        raise HTTPException(422, "Image runtime provenance is incomplete")
    for key in ("entrypoint", "cmd", "env"):
        items = runtime[key]
        if (
            not isinstance(items, list)
            or len(items) > 128
            or any(not isinstance(item, str) or "\x00" in item or len(item.encode()) > 4096 for item in items)
        ):
            raise HTTPException(422, "Image runtime arguments exceed instance limits")
    if any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", entry, re.S) for entry in runtime["env"]):
        raise HTTPException(422, "Invalid image environment")
    directory = runtime["working_dir"] or "/"
    if not isinstance(directory, str) or not directory.startswith("/") or "\x00" in directory or len(directory) > 4096:
        raise HTTPException(422, "Invalid image working directory")
    user = runtime["user"] or "0"
    if not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+(?::[A-Za-z0-9_.-]+)?", user):
        raise HTTPException(422, "Invalid image runtime user")
    return runtime


async def _snapshot_inputs(session, req, actor, settings):
    """Resolve and gate managed inputs before provider preflight, and again under admission locks."""
    # Import lazily: API owns visibility and CAS locks, not a second visibility policy.
    from palimpsest_local.image_manifest import manifest_digest

    source_id = req.get("source_instance_id")
    source = await owned(session, source_id, package_target_project_id(actor), actor["user_id"]) if source_id else None
    digests = source.spec_json["layer_digests"] if source else req["layer_digests"]
    job = None
    if source is None:
        from palimpsest_hub.image_models import PalimpsestHubImageJob

        if req.get("image_job_id"):
            job = await session.get(PalimpsestHubImageJob, req["image_job_id"])
            if job is None or job.project_id != package_target_project_id(actor) or job.created_by != actor["user_id"]:
                raise HTTPException(404, "Image job not found")
            if not digests:
                digests = job.output_digests
            if job.status != "complete" or job.output_digests != digests:
                raise HTTPException(422, "Image job must be complete and match the exact ordered layer stack")
        elif digests:
            from palimpsest_hub.models import RuntimeBlobReference

            candidates = select(RuntimeBlobReference.resource_id).where(
                RuntimeBlobReference.resource_kind == "image-job", RuntimeBlobReference.digest == digests[0]
            )
            jobs = (
                await session.scalars(
                    select(PalimpsestHubImageJob).where(
                        PalimpsestHubImageJob.id.in_(candidates),
                        exact_identity(PalimpsestHubImageJob.project_id, package_target_project_id(actor)),
                        exact_identity(PalimpsestHubImageJob.created_by, actor["user_id"]),
                        PalimpsestHubImageJob.status == "complete",
                    )
                )
            ).all()
            matches = [item for item in jobs if item.output_digests == digests]
            ordinary = [item for item in matches if not is_managed(item)]
            if ordinary:
                matches = ordinary
            if matches:
                job = matches[0]
                if any(item.result_json != job.result_json for item in matches[1:]):
                    raise HTTPException(
                        422, "Select image_job_id to disambiguate identical layer bytes with different runtime metadata"
                    )
    binding_spec = {"layer_digests": digests}
    if source and source.spec_json.get("published_image_id"):
        binding_spec.update(
            published_image_id=source.spec_json["published_image_id"],
            published_manifest_digest=source.spec_json["published_manifest_digest"],
        )
    elif job and isinstance((job.result_json or {}).get("manifest"), dict):
        binding_spec.update(
            published_image_id=job.id,
            published_manifest_digest=manifest_digest(job.result_json["manifest"]),
        )
    published = await _published_layers(session, binding_spec, actor)
    if job is not None or published is not None:
        await guard_runtime(
            session,
            published["id"] if published is not None else job.id,
            published["manifest_digest"] if published is not None else None,
            actor,
            request=req,
            job=job,
            settings=settings,
        )
    if "volumes" in req:
        refuse_selector(VolumeSelectorError("volumes requires an exact managed devcontainer image job"))
    if not digests:
        raise HTTPException(422, "An explicit complete layer stack is required")
    return source, digests, job, published


async def snapshot(session, req, actor, store, settings=None):
    source, digests, job, published = await _snapshot_inputs(session, req, actor, settings)
    previous = None
    layers = []
    base_digest = None
    modes = set()
    if published is not None:
        from palimpsest_hub.services.published_images import PLATFORM_ARCH

        # A sealed image's declared platform decides; the arch label on a shared payload row
        # only records whoever first registered identical bytes.
        published_arch = PLATFORM_ARCH.get(published["manifest"]["platform"])
    for digest in digests:
        layer = await _runtime_layer(session, digest, actor, published)
        config = layer.config_json or {}
        if (
            layer.kind not in ("squashfs", "image-payload")
            or layer.media_type != MEDIA_TYPE_LAYER_SQUASHFS
            or (published_arch if published is not None else layer.arch) != "x86_64"
        ):
            raise HTTPException(422, "Instance inputs must be x86_64 SquashFS runtime layers")
        if layer.size_bytes <= 0 or not store.exists(digest):
            raise HTTPException(422, "Instance layer stack is incomplete or unavailable")
        if (job is not None or (source is not None and source.spec_json["mode"] == "oci-chroot")) and config.get(
            "base_image_digest"
        ) is None:
            if layer.parent_digest is not None:
                raise HTTPException(422, "OCI physical layers must use contextual image-job graph provenance")
            modes.add("oci-chroot")
        elif config.get("base_image_digest"):
            if layer.parent_digest != previous:
                raise HTTPException(422, "Application layer parent chain is incomplete")
            modes.add("application")
            if base_digest and base_digest != config["base_image_digest"]:
                raise HTTPException(422, "Application layer base provenance differs")
            base_digest = config["base_image_digest"]
        elif previous and modes == {"application"}:
            if layer.parent_digest != previous:
                raise HTTPException(422, "Application layer parent chain is incomplete")
        else:
            raise HTTPException(422, "Layer runtime mode/provenance is not supported")
        previous = digest
        layers.append({"digest": digest, "size_bytes": layer.size_bytes})
    if len(modes) != 1:
        raise HTTPException(422, "Layer stack mixes incompatible runtime modes")
    mode = next(iter(modes))
    if mode == "application":
        base = await _runtime_layer(session, base_digest, actor, None)
        if base.kind != "cloud-image" or base.arch != "x86_64":
            raise HTTPException(422, "Application layer cloud base provenance is unavailable or incompatible")
    if source:
        if source.spec_json["mode"] != mode or source.spec_json.get("base_image_digest") != base_digest:
            raise HTTPException(409, "Retained instance layer provenance changed")
        runtime = validate_runtime(source.spec_json["runtime"])
        provenance = source.spec_json.get("provenance")
    elif mode == "oci-chroot":
        # Exact completed project job, not a user-written descriptor flag, is authority.
        if job is None:
            raise HTTPException(422, "Exact completed project image-job provenance is required")
        runtime = validate_runtime(job.result_json["runtime"])
        provenance = job.result_json["source"]
    else:
        runtime = {"entrypoint": [], "cmd": [], "env": [], "working_dir": "/", "user": "0"}
        provenance = {"base_image_digest": base_digest}
    command = (
        ["/bin/k3s"] if req.get("cluster_profile") else req["command"] or [*runtime["entrypoint"], *runtime["cmd"]]
    )
    if not command:
        raise HTTPException(422, "An executable command or image default command is required")
    if len(command) > 128 or sum(len(arg.encode()) for arg in command) > 16384 or not command[0]:
        raise HTTPException(422, "Resolved runtime command exceeds instance argument limits")
    stop_signal = None
    if oci_root.selected(req):
        oci_root.require_image(mode, job, source)
        stop_signal = oci_root.image_stop_signal(job, source)
    return {
        **req,
        **(
            {"published_image_id": published["id"], "published_manifest_digest": published["manifest_digest"]}
            if published
            else {}
        ),
        **({"published_visibility": published["visibility"]} if published else {}),
        "layer_digests": list(digests),
        "layers": layers,
        "mode": mode,
        "runtime": runtime,
        **({"stop_signal": stop_signal} if stop_signal is not None else {}),
        "provenance": provenance,
        "base_image_digest": base_digest,
        "command": command,
    }


async def create(factory, store, settings, actor, conn, req):
    from palimpsest_hub.api.hub import _legacy_download, _locked_blobs

    project = request_project(actor, conn)
    await _legacy_download(actor)
    # `oci-chroot` is the meaning of an absent key: it is neither digested nor stored.
    req = oci_root.normalized(req)
    if req["writable_gib"] > settings.palimpsest_hub_instance_max_writable_gib:
        raise HTTPException(422, "Writable filesystem capacity exceeds configured limit")
    # Adding an opt-in selector must not invalidate pre-upgrade CPU idempotency.
    digest_req = {
        key: item
        for key, item in req.items()
        if (
            key not in ("gpu_profile", "cluster_profile", "cluster_server_id", "key_name", "restart")
            or item is not None
        )
        and not (key == "lifecycle" and item == "service")
    }
    digest = (
        "sha256:" + hashlib.sha256(json.dumps(digest_req, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    # Discover only immutable candidate identities without a writer mutex. Every
    # publication/admission takes lexical CAS locks BEFORE a SQL write fence.
    async with factory() as session:
        old = await session.scalar(
            select(PalimpsestHubInstance).where(
                exact_identity(PalimpsestHubInstance.project_id, project),
                PalimpsestHubInstance.request_id == req["request_id"],
            )
        )
        if old is not None:
            if old.spec_json.get("published_visibility") == "private" and old.created_by != actor["user_id"]:
                raise HTTPException(404, "Instance not found")
            if old.request_digest != digest:
                raise HTTPException(409, "request_id is already bound to a different immutable request")
            if not create_unstarted(old):
                return projection(old)
            unstarted = old.id
        else:
            unstarted = None
    if unstarted is not None:
        return await start_create(factory, settings, actor, conn, project, unstarted)
    async with factory() as session:
        # Refuse an unavailable runtime before quota reads, admission locks or any allocation.
        oci_root.admit_request(req, settings, project)
        _, digests, _, published = await _snapshot_inputs(session, req, actor, settings)
        # Replays above stay idempotent; only a new allocation needs the access preflight.
        await run_blocking(
            preflight.require,
            conn,
            actor,
            preflight.PreflightNeed(
                volume_gib=req["boot_gib"],
                flavor_id=req["flavor_id"],
                ports=1,
            ),
            interface=settings.os_interface,
            region_name=settings.os_region_name,
        )
        lock_digests = list(digests)
        for layer_digest in set(digests):
            layer = await _runtime_layer(session, layer_digest, actor, published)
            base = (layer.config_json or {}).get("base_image_digest")
            if base:
                lock_digests.append(base)
    async with (
        _locked_blobs(store, lock_digests),
        sql_mutex(factory, "build-api:instance-project:" + project) as session,
    ):
        old = await session.scalar(
            select(PalimpsestHubInstance).where(
                exact_identity(PalimpsestHubInstance.project_id, project),
                PalimpsestHubInstance.request_id == req["request_id"],
            )
        )
        if old is not None:
            if old.spec_json.get("published_visibility") == "private" and old.created_by != actor["user_id"]:
                raise HTTPException(404, "Instance not found")
            if old.request_digest != digest:
                raise HTTPException(409, "request_id is already bound to a different immutable request")
            return projection(old)
        active = await session.scalar(
            select(func.count())
            .select_from(PalimpsestHubInstance)
            .where(exact_identity(PalimpsestHubInstance.project_id, project), PalimpsestHubInstance.status != "deleted")
        )
        if active >= settings.palimpsest_hub_max_instances_per_project:
            raise HTTPException(429, "Project instance limit reached")
        spec = await snapshot(session, req, actor, store, settings)
        spec["gpu"] = qualified_gpu(spec, project, settings)
        spec["cluster"] = await cluster_snapshot(session, spec, actor, conn, settings)
        if oci_root.selected(spec):
            # Only an oci-root row carries this key; an oci-chroot row is stored exactly as before.
            spec["oci_root"] = oci_root.qualified(spec, settings)
            oci_root.require_capacity(spec)
        if not set(spec["layer_digests"]) <= set(lock_digests) or (
            spec["base_image_digest"] and spec["base_image_digest"] not in lock_digests
        ):
            raise HTTPException(409, "Layer provenance changed during admission; retry the request")
        if sum(layer["size_bytes"] for layer in spec["layers"]) > settings.palimpsest_hub_max_blob_bytes:
            raise HTTPException(422, "Layer stack exceeds configured byte limit")
        try:
            await run_blocking(
                provider_inputs,
                conn,
                spec,
                project,
                settings.palimpsest_hub_instance_max_boot_gib,
                oci_root.base_images(spec, settings),
                spec["gpu"],
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "Provider input validation unavailable") from None
        spec["_boot_prepare"] = {
            "version": 1,
            "phase": "volume_not_attempted",
            "volume_create_attempted": False,
            "server_create_attempted": False,
        }
        await payload_authority(actor, conn, session, spec)
        now = datetime.now(UTC)
        row = PalimpsestHubInstance(
            id=str(uuid.uuid4()),
            project_id=project,
            created_by=actor["user_id"],
            request_id=req["request_id"],
            request_digest=digest,
            name=req["name"],
            spec_json=spec,
            source_instance_id=req.get("source_instance_id"),
            status="uncertain",
            error_code="create_pending",
            capability_hash=None,
            capability_expires_at=now + timedelta(seconds=settings.palimpsest_hub_instance_bootstrap_ttl_seconds),
            created_at=now,
            updated_at=now,
        )
        if spec["cluster"] is not None:
            spec["cluster"]["node_name"] = "pal-" + uuid.UUID(row.id).hex
        delegation = None
        if req.get("lifecycle") == "dev":
            # The owner's own request mints the instance-lifetime trust that later lets the worker
            # shelve this server; nothing is allocated if the owner cannot delegate.
            from palimpsest_hub.services import instance_lifecycle as lifecycle

            delegation = await lifecycle.admit_trust(actor, project, settings)
        try:
            session.add(row)
            if delegation is not None:
                session.add(lifecycle.new_row(row.id, project, delegation, now))
            for bound_digest in dict.fromkeys(
                [*spec["layer_digests"], *([spec["base_image_digest"]] if spec["base_image_digest"] else [])]
            ):
                await retain_blob(session, bound_digest, "instance", row.id)
            await session.commit()  # Durable intent precedes the first allocation; never replay it.
        except BaseException:
            if delegation is not None:
                # Also on cancellation: a leaked trust would stay valid until its expiry.
                with suppress(BaseException):
                    await asyncio.shield(lifecycle.discard_trust(actor, delegation))
            raise
        instance_id = row.id
    return await start_create(factory, settings, actor, conn, project, instance_id)


def create_unstarted(row):
    """The Hub itself took the volume intent back unsent: only then may a replay start the create."""
    state = preparation(row)
    return bool(
        state
        and state.get("unsent") is True
        and state["phase"] == "volume_not_attempted"
        and not state.get("terminal")
        and row.status == "uncertain"
    )


async def start_create(factory, settings, actor, conn, project, instance_id):
    # Under the mutex the phase is read again, and authority and quota are checked again.
    async with sql_mutex(factory, "build-api:instance:" + instance_id) as session:
        row = await owned(session, instance_id, project, actor["user_id"])
        await advance_prepared_boot(session, row, actor, conn, settings, allocate=True)
        return projection(row)


def preparation(row):
    state = row.spec_json.get("_boot_prepare")
    phases = {
        "volume_not_attempted",
        "volume_create_uncertain",
        "volume_waiting",
        "nova_not_attempted",
        "nova_create_uncertain",
        "nova_observed",
    }
    return (
        state
        if isinstance(state, dict)
        and type(state.get("version")) is int
        and state["version"] == 1
        and state.get("phase") in phases
        else None
    )


def server_create_attempted(row):
    state = preparation(row)
    if state is None or type(state.get("server_create_attempted")) is not bool:
        return None
    if row.server_id is not None:
        return True
    if state["phase"] in ("nova_create_uncertain", "nova_observed"):
        return True
    return state["server_create_attempted"]


def provider_phase(row):
    state = preparation(row)
    if state is None:
        return "legacy"
    if row.status == "deleted":
        return "deleted"
    if row.status == "deleting":
        if state.get("delete_phase") == "uncertain":
            return "uncertain"
        return "delete_volume_ready" if state.get("delete_ready") else "delete_volume_pending"
    if state.get("terminal"):
        return "uncertain"
    return {
        "volume_not_attempted": "uncertain",
        "volume_create_uncertain": "uncertain",
        "volume_waiting": "volume_preparing",
        "nova_not_attempted": "volume_ready",
        "nova_create_uncertain": "server_attempted",
        "nova_observed": "server_attempted",
    }[state["phase"]]


def preparation_update(row, **changes):
    # JSON columns do not track nested mutations; always replace the whole value.
    row.spec_json = {**row.spec_json, "_boot_prepare": {**preparation(row), **changes}}
    row.updated_at = datetime.now(UTC)


def intent_snapshot(row):
    return {
        key: getattr(row, key)
        for key in ("spec_json", "status", "error_code", "capability_hash", "boot_volume_id", "server_id")
    }


async def revert_unsent_intent(session, instance_id, intent, before):
    """Take back a committed intent whose provider call was never made.

    Only the request that committed the intent may call, and only after it holds the mutex
    again; it gives up instead. The mutex is held by someone else here, so the row lock and
    an unchanged row decide: a holder that already wrote wins and the intent stays uncertain.
    """
    row = await session.get(
        PalimpsestHubInstance, instance_id, with_for_update={"nowait": True}, populate_existing=True
    )
    if row is None or intent_snapshot(row) != intent:
        await session.rollback()
        return
    for key, item in before.items():
        setattr(row, key, item)
    row.updated_at = datetime.now(UTC)
    await session.commit()


async def preparation_refence(session, row, *, unsent=None):
    # A durable intent commit releases sql_mutex's transaction lock. Retake the
    # SAME mutex and refresh before continuing, never trust the pre-commit row.
    # A lock timeout here comes before the effect of the committed intent, so ask for the
    # lock again a few times. `unsent` is (intent, state before it) to take back on giving up.
    identity = row.id
    name = "build-api:instance:" + row.id  # A rollback expires the row.
    for attempt in range(REFENCE_ATTEMPTS):
        try:
            if getattr((await session.connection()).dialect, "is_mariadb", False):
                # The server default (50 s) for each attempt would outlast the client and its proxy.
                await session.execute(
                    text(
                        "SELECT name FROM palimpsest_worker_leases WHERE name = :name "
                        f"FOR UPDATE WAIT {REFENCE_WAIT_SECONDS}"
                    ),
                    {"name": name},
                )
            await session.execute(
                update(PalimpsestWorkerLease)
                .where(PalimpsestWorkerLease.name == name)
                .values(token=uuid.uuid4().hex, expires_at=datetime.now(UTC))
            )
            break
        except OperationalError as exc:
            await session.rollback()
            if not mutex_timeout(exc):
                raise
            if attempt == REFENCE_ATTEMPTS - 1:
                if unsent is not None:
                    with suppress(Exception):  # Best effort: the uncertain intent is safe, only stuck.
                        await revert_unsent_intent(session, identity, *unsent)
                raise MutexBusy("Resource is busy with another operation") from None
    await session.refresh(row)


def can_continue_preparation(row, phase):
    state = preparation(row)
    return (
        state is not None
        and state["phase"] == phase
        and not state.get("terminal")
        and row.status not in ("deleting", "deleted")
    )


def volume_markers(row):
    return {
        MARKER: row.id,
        "palimpsest_request_digest": row.request_digest,
        "palimpsest_volume_role": "boot",
        "palimpsest_image_id": row.spec_json["image_id"],
    }


def checked_prepared_volume(row, volume, *, image_required=False):
    metadata = value(volume, "metadata", {}) or {}
    image = (value(volume, "volume_image_metadata", {}) or {}).get("image_id")
    if (
        value(volume, "project_id", value(volume, "os-vol-tenant-attr:tenant_id")) != row.project_id
        or any(metadata.get(key) != item for key, item in volume_markers(row).items())
        or value(volume, "size") != row.spec_json["boot_gib"]
        or (image is not None and image != row.spec_json["image_id"])
        or (image_required and image != row.spec_json["image_id"])
    ):
        raise HTTPException(409, "Prepared boot volume ownership or image intent does not match")
    uuid.UUID(str(value(volume, "id", "")))
    return volume


def get_exact_prepared_volume(conn, row, volume_id):
    try:
        volume = conn.block_storage.get_volume(volume_id)
    except Exception as exc:
        if getattr(exc, "status_code", None) == 404:
            return None
        raise
    if volume is None:
        raise HTTPException(502, "Provider did not prove prepared volume presence or absence")
    if str(value(volume, "id", "")) != volume_id:
        raise HTTPException(409, "Provider returned a different prepared boot volume identity")
    return checked_prepared_volume(row, volume)


def get_prepared_volume(conn, row):
    if row.boot_volume_id:
        return get_exact_prepared_volume(conn, row, row.boot_volume_id)
    # Exhaust the project inventory before adopting anything. A truncated or
    # ambiguous read is not absence and cannot authorize another POST.
    matches = []
    for index, volume in enumerate(conn.block_storage.volumes(details=True)):
        if index >= 1000:
            raise HTTPException(409, "Prepared volume recovery inventory exceeds observation bound")
        metadata = value(volume, "metadata", {}) or {}
        if value(volume, "project_id", value(volume, "os-vol-tenant-attr:tenant_id")) == row.project_id and all(
            metadata.get(key) == item for key, item in volume_markers(row).items()
        ):
            if value(volume, "attachments", []):
                raise HTTPException(409, "Cannot recover an already attached prepared boot volume")
            matches.append(checked_prepared_volume(row, volume))
    if len(matches) > 1:
        raise HTTPException(409, "Prepared boot volume intent marker is ambiguous")
    return matches[0] if matches else None


def fail_preparation(row, code, *, no_call=None):
    row.status, row.error_code, row.capability_hash = "error", code, None
    preparation_update(row, terminal=True)
    if no_call == "volume":
        preparation_update(row, phase="volume_not_attempted", volume_create_attempted=False)
    elif no_call == "server":
        preparation_update(row, phase="nova_not_attempted", server_create_attempted=False)


async def allocation_authority(session, row, actor, conn, settings, *, no_call, preflight_phase):
    """Revalidate after slow provider reads, without renewing the accepted expiry."""
    spec = row.spec_json
    try:
        gpu = qualified_gpu(spec, row.project_id, settings)
        if gpu != spec["gpu"] or qualified_cluster(spec, row.project_id, settings) != (spec.get("cluster") or {}).get(
            "qualification"
        ):
            raise HTTPException(422, "Runtime qualification changed before allocation")
        if oci_root.selected(spec) and oci_root.qualified(spec, settings) != spec.get("oci_root"):
            raise HTTPException(422, "oci-root carrier qualification changed before allocation")
        await run_blocking(
            provider_inputs,
            conn,
            spec,
            row.project_id,
            settings.palimpsest_hub_instance_max_boot_gib,
            oci_root.base_images(spec, settings),
            gpu,
        )
        if spec.get("cluster") and spec["cluster"]["role"] == "agent":
            source = await owned(session, spec["cluster"]["server_instance_id"], row.project_id, actor["user_id"])
            require_cluster_source(source, spec, actor, settings, spec["cluster"]["qualification"])
            address = await run_blocking(server_address, conn, source, spec["network_id"])
            if address != spec["cluster"]["server_address"]:
                raise HTTPException(409, "Cluster source network identity changed")
            await session.refresh(source, with_for_update=True)
            require_cluster_source(source, spec, actor, settings, spec["cluster"]["qualification"])
    except Exception as exc:
        fail_preparation(row, "create_inputs_changed", no_call=no_call)
        await session.commit()
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(502, "Provider input validation unavailable") from None
    try:
        need = (
            preflight.PreflightNeed(
                instances=1,
                volumes=1,
                volume_gib=spec["boot_gib"],
                flavor_id=spec["flavor_id"],
                ports=1,
            )
            if preflight_phase == "volume"
            else preflight.PreflightNeed(
                instances=1,
                volumes=0,
                volume_gib=0,
                flavor_id=spec["flavor_id"],
                ports=1,
            )
        )
        await run_blocking(
            preflight.require,
            conn,
            actor,
            need,
            interface=settings.os_interface,
            region_name=settings.os_region_name,
        )
    except HTTPException:
        fail_preparation(row, "preflight_failed", no_call=no_call)
        await session.commit()
        raise
    # Preflight errors retain their structured 4xx response.
    try:
        await payload_authority(actor, conn, session, spec)
    except HTTPException:
        fail_preparation(row, "create_authority_revoked", no_call=no_call)
        await session.commit()
        raise
    if aware(row.capability_expires_at) <= datetime.now(UTC):
        fail_preparation(row, "create_bootstrap_expired", no_call=no_call)
        await session.commit()
        return False
    return True


async def advance_prepared_boot(session, row, actor, conn, settings, *, allocate=False, launch=False):
    state = preparation(row)
    if not state or row.status in ("deleting", "deleted"):
        return
    if state.get("terminal"):
        # Expiry/revocation ends allocation authority, not ownership recovery.
        # Keep the terminal cause while binding one exact previously-called root.
        if state["phase"] != "volume_not_attempted":
            try:
                volume = await run_blocking(get_prepared_volume, conn, row)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(502, "Provider prepared volume observation unavailable") from None
            if volume is not None:
                row.boot_volume_id = str(value(volume, "id"))
                row.updated_at = datetime.now(UTC)
                await session.commit()
        return
    phase = state["phase"]
    if phase in ("nova_create_uncertain", "nova_observed"):
        return  # The Nova POST may already have happened. Observation only.
    if aware(row.capability_expires_at) <= datetime.now(UTC):
        fail_preparation(row, "create_bootstrap_expired")
        await session.commit()
        return
    # An inventory reader can observe settlement, never spend accepted authority.
    may_allocate = (
        allocate
        and settings is not None
        and actor is not None
        and actor.get("user_id") == row.created_by
        and "packages:write" in actor.get("package_actions", ())
    )
    if phase == "volume_not_attempted":
        if not may_allocate or not await allocation_authority(
            session, row, actor, conn, settings, no_call="volume", preflight_phase="volume"
        ):
            return
        before = intent_snapshot(row)
        before["spec_json"] = {**row.spec_json, "_boot_prepare": {**state, "unsent": True}}
        preparation_update(row, phase="volume_create_uncertain", volume_create_attempted=True)
        row.status, row.error_code = "uncertain", "provider_volume_create_uncertain"
        intent = intent_snapshot(row)
        await session.commit()  # Crash after this commit MUST NOT replay Cinder POST.
        await preparation_refence(session, row, unsent=(intent, before))
        if not can_continue_preparation(row, "volume_create_uncertain"):
            if preparation(row)["phase"] == "volume_create_uncertain":
                preparation_update(row, phase="volume_not_attempted", volume_create_attempted=False, terminal=True)
                if row.status == "deleting":
                    row.status, row.error_code = "deleted", None
                    preparation_update(row, delete_phase="absent", delete_ready=False)
                await session.commit()
            return
        if not await allocation_authority(
            session, row, actor, conn, settings, no_call="volume", preflight_phase="volume"
        ):
            return
        try:
            volume = await run_blocking(
                conn.block_storage.create_volume,
                name=row.name + "-boot",
                size=row.spec_json["boot_gib"],
                image_id=row.spec_json["image_id"],
                metadata=volume_markers(row),
            )
            # Cinder's create response is partial: only its UUID selects the
            # authoritative detail read. Never bind or launch from POST fields.
            volume_id = str(value(volume, "id", ""))
            uuid.UUID(volume_id)
            volume = await run_blocking(get_exact_prepared_volume, conn, row, volume_id)
            if volume is None or value(volume, "attachments", []):
                raise HTTPException(409, "Created boot volume is absent or already attached")
        except Exception:
            # Provider uncertainty is already durable. Never retry POST or a
            # possibly-failed SQL COMMIT in a provider exception handler.
            return
        row.boot_volume_id = str(value(volume, "id"))
        preparation_update(row, phase="volume_waiting")
        row.status, row.error_code = "booting", "create_boot_volume_pending"
        await session.commit()
        await preparation_refence(session, row)
        if not can_continue_preparation(row, "volume_waiting"):
            return
    try:
        volume = await run_blocking(get_prepared_volume, conn, row)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Provider prepared volume observation unavailable") from None
    if volume is None:
        if row.boot_volume_id:
            fail_preparation(row, "provider_boot_volume_missing")
            await session.commit()
        return
    row.boot_volume_id = str(value(volume, "id"))
    preparation_update(row, phase="volume_waiting")
    row.status, row.error_code = "booting", "create_boot_volume_pending"
    status = str(value(volume, "status", "UNKNOWN")).lower()
    if status in ("creating", "downloading"):
        if may_allocate:
            try:
                await payload_authority(actor, conn, session, row.spec_json)
            except HTTPException:
                fail_preparation(row, "create_authority_revoked")
                await session.commit()
                raise
        if aware(row.capability_expires_at) <= datetime.now(UTC):
            fail_preparation(row, "create_bootstrap_expired")
        await session.commit()
        return
    if status != "available" or value(volume, "attachments", []):
        fail_preparation(row, "provider_boot_volume_error")
        await session.commit()
        return
    checked_prepared_volume(row, volume, image_required=True)
    preparation_update(row, phase="nova_not_attempted")
    await session.commit()
    await preparation_refence(session, row)
    if not can_continue_preparation(row, "nova_not_attempted"):
        return
    if (
        not launch
        or not may_allocate
        or not await allocation_authority(
            session, row, actor, conn, settings, no_call="server", preflight_phase="server"
        )
    ):
        return
    # Final volume observation precedes the final original-human fence.
    volume = await run_blocking(get_prepared_volume, conn, row)
    if volume is None or str(value(volume, "status", "")).lower() != "available" or value(volume, "attachments", []):
        fail_preparation(row, "provider_boot_volume_error")
        await session.commit()
        return
    checked_prepared_volume(row, volume, image_required=True)
    try:
        await payload_authority(actor, conn, session, row.spec_json)
    except HTTPException:
        fail_preparation(row, "create_authority_revoked")
        await session.commit()
        raise
    if aware(row.capability_expires_at) <= datetime.now(UTC):
        fail_preparation(row, "create_bootstrap_expired")
        await session.commit()
        return
    spec = row.spec_json
    token = secrets.token_urlsafe(32)
    session_token = None
    # Only the restart-status report uses this; it outlives the single-use bootstrap capability.
    restart_token = secrets.token_urlsafe(32) if restart_policy(spec) == "unless-stopped" else None
    if spec.get("lifecycle") == "dev":
        from palimpsest_hub.services import instance_lifecycle as lifecycle

        session_token, session_hash = lifecycle.new_capability()
    guest = {
        "instance_id": row.id,
        "origin": settings.palimpsest_hub_package_public_origin.rstrip("/"),
        "capability": token,
        "expires_at": int(aware(row.capability_expires_at).timestamp()),
        "layers": spec["layers"],
        "mode": spec["mode"],
        "runtime": spec["runtime"],
        **({"gpu": spec["gpu"]} if spec["gpu"] is not None else {}),
        **(
            {"cluster": {key: item for key, item in spec["cluster"].items() if key != "qualification"}}
            if spec.get("cluster") is not None
            else {}
        ),
        "writable_bytes": spec["writable_gib"] * 1024**3,
        "command": spec["command"],
        "readiness_argv": spec["readiness_argv"],
        "ca_certificates": list(settings.palimpsest_hub_instance_ca_certificates),
        **(
            {
                "session_report": {
                    "capability": session_token,
                    "interval_seconds": settings.palimpsest_hub_session_report_interval_seconds,
                }
            }
            if session_token is not None
            else {}
        ),
        **({"restart": {"policy": "unless-stopped", "capability": restart_token}} if restart_token is not None else {}),
    }
    # The carrier's PID 1 reads one JSON document; it has no cloud-init and receives no runner code.
    rendered = oci_root.render_user_data(guest, spec) if oci_root.selected(spec) else render_bootstrap(guest)
    user_data = base64.b64encode(rendered.encode()).decode()
    if len(user_data) > 65535:
        fail_preparation(row, "create_bootstrap_input_limit")
        await session.commit()
        return
    row.capability_hash = hashlib.sha256(token.encode()).hexdigest()
    if restart_token is not None:
        row.spec_json = {
            **row.spec_json,
            "restart_capability_hash": hashlib.sha256(restart_token.encode()).hexdigest(),
        }
    if session_token is not None:
        if spec["gpu"] is None and spec.get("cluster") is None:
            # Stamp the runner actually sent, not the version that only prepared the boot volume.
            row.spec_json = {**row.spec_json, "resume_without_probe": True}
        await lifecycle.bind_capability(session, row.id, session_hash)
    before = {**intent_snapshot(row), "capability_hash": None}
    preparation_update(row, phase="nova_create_uncertain", server_create_attempted=True)
    row.status, row.error_code = "uncertain", "provider_create_uncertain"
    intent = intent_snapshot(row)
    await session.commit()  # Only this request holds raw token; never replay Nova POST.
    await preparation_refence(session, row, unsent=(intent, before))
    if (
        not can_continue_preparation(row, "nova_create_uncertain")
        or row.capability_hash != hashlib.sha256(token.encode()).hexdigest()
    ):
        if preparation(row)["phase"] == "nova_create_uncertain":
            preparation_update(row, phase="nova_not_attempted", server_create_attempted=False, terminal=True)
            row.capability_hash = None
            await session.commit()
        return
    # Reacquire cluster-source authority/lock, settings, human and payload after
    # the commit and potentially slow mutex wait; retain these locks through POST.
    if not await allocation_authority(session, row, actor, conn, settings, no_call="server", preflight_phase="server"):
        return
    bootstrap_expires_at = guest["expires_at"]
    create_not_sent = object()
    expired_without_call = False

    def create_server():
        nonlocal expired_without_call
        # Executor dispatch may outlive the final authority fence. Use the
        # guest's floored deadline, not the later fractional SQL timestamp.
        # Only this sentinel proves that Nova was never called.
        if datetime.now(UTC).timestamp() >= bootstrap_expires_at:
            expired_without_call = True
            return create_not_sent
        return conn.compute.create_server(
            **({"key_name": spec["key_name"]} if spec.get("key_name") else {}),
            name=spec["name"],
            flavor_id=spec["flavor_id"],
            networks=[{"uuid": spec["network_id"]}],
            security_groups=[{"name": gid} for gid in spec["security_group_ids"]],
            block_device_mapping_v2=[
                {
                    "boot_index": "0",
                    "uuid": row.boot_volume_id,
                    "source_type": "volume",
                    "destination_type": "volume",
                    "delete_on_termination": True,
                }
            ],
            metadata={MARKER: row.id, "palimpsest_request_digest": row.request_digest},
            user_data=user_data,
        )

    async def commit_expired_without_call():
        # The prepared Cinder root remains owned and reserved for exact cleanup.
        fail_preparation(row, "create_bootstrap_expired", no_call="server")
        row.updated_at = datetime.now(UTC)
        task = asyncio.create_task(session.commit())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        task.result()
        return cancelled

    try:
        server = await run_blocking(create_server)
    except asyncio.CancelledError:
        # run_blocking drains the worker before re-raising cancellation. Commit
        # definite no-call evidence before releasing the original SQL fence.
        if expired_without_call:
            await commit_expired_without_call()
        raise
    except Exception:
        row.status, row.error_code = "uncertain", "provider_create_uncertain"
    else:
        if server is create_not_sent:
            cancelled = await commit_expired_without_call()
            if cancelled:
                raise asyncio.CancelledError
            return
        try:
            server_id = str(value(server, "id", ""))
            uuid.UUID(server_id)
            row.server_id = server_id
            preparation_update(row, phase="nova_observed")
            row.status, row.error_code = "booting", None
        except Exception:
            row.status, row.error_code = "uncertain", "provider_create_uncertain"
    row.updated_at = datetime.now(UTC)
    await session.commit()


def exact_server(conn, row):
    """Inspect ownership AND exact intent marker before any lifecycle effect."""
    state = preparation(row)
    if state and state["phase"] not in ("nova_create_uncertain", "nova_observed"):
        return None
    server = conn.compute.get_server(row.server_id) if row.server_id else None
    if server is None and row.server_id is None:
        matches = []
        for index, candidate in enumerate(conn.compute.servers(details=True)):
            if index >= 1000:
                raise HTTPException(409, "Provider instance recovery inventory exceeds observation bound")
            if (
                value(candidate, "project_id") == row.project_id
                and (value(candidate, "metadata", {}) or {}).get(MARKER) == row.id
                and (value(candidate, "metadata", {}) or {}).get("palimpsest_request_digest") == row.request_digest
            ):
                matches.append(candidate)
        if len(matches) > 1:
            raise HTTPException(409, "Provider intent marker is ambiguous")
        server = matches[0] if matches else None
    if server is not None and (
        row.server_id is not None
        and str(value(server, "id", "")) != row.server_id
        or value(server, "project_id") != row.project_id
        or (value(server, "metadata", {}) or {}).get(MARKER) != row.id
        or (value(server, "metadata", {}) or {}).get("palimpsest_request_digest") != row.request_digest
    ):
        raise HTTPException(409, "Provider instance ownership or intent marker does not match")
    return server


def inspect_boot_volume(conn, row, server, *, deleting=False):
    """Bind the one original image boot volume; never auto-delete a later attachment."""
    attachments = list(conn.compute.volume_attachments(value(server, "id"), microversion="2.79"))
    if deleting and not attachments and preparation(row) and row.boot_volume_id:
        volume = get_prepared_volume(conn, row)
        if volume is not None and not value(volume, "attachments", []):
            return row.boot_volume_id
    root_device = value(server, "root_device_name")
    boot = []
    for attachment in attachments:
        volume_id = str(value(attachment, "volume_id", value(attachment, "id", "")))
        dot = value(attachment, "delete_on_termination")
        if type(dot) is not bool:
            raise HTTPException(409, "Provider must expose volume delete-on-termination ownership")
        is_boot = (
            row.boot_volume_id == volume_id
            if row.boot_volume_id
            else value(attachment, "boot_index") in (0, "0")
            or (root_device is not None and value(attachment, "device") == root_device)
            or (len(attachments) == 1 and dot)
        )
        if is_boot:
            volume = conn.block_storage.get_volume(volume_id)
            if preparation(row):
                checked_prepared_volume(row, volume, image_required=True)
            owner = value(volume, "project_id", value(volume, "os-vol-tenant-attr:tenant_id"))
            attached = value(volume, "attachments", []) or []
            image_meta = value(volume, "volume_image_metadata", {}) or {}
            if image_meta.get("image_id") != row.spec_json["image_id"]:
                raise HTTPException(409, "Boot volume image provenance does not match original create intent")
            if (
                volume is None
                or owner != row.project_id
                or not dot
                or not (
                    any(value(item, "server_id") == value(server, "id") for item in attached)
                    # An offloaded server keeps its boot volume reserved; it must not be held by another server.
                    or (
                        str(value(server, "status", "")).upper().startswith("SHELVED")
                        and all(value(item, "server_id") in (None, value(server, "id")) for item in attached)
                    )
                    # Nova detaches the prepared volume when no host could build the server, yet still lists it there.
                    or (
                        deleting
                        and preparation(row)
                        and str(value(server, "status", "")).upper() == "ERROR"
                        and (
                            str(value(volume, "status", "")).lower() == "available"
                            # Without any valid host the volume stays reserved for the server that never ran.
                            or str(value(volume, "status", "")).lower() == "reserved"
                            and value(server, "launched_at", value(server, "OS-SRV-USG:launched_at")) is None
                        )
                        and not attached
                    )
                )
                or value(volume, "bootable", value(volume, "is_bootable")) not in (True, "true")
            ):
                raise HTTPException(409, "Original boot volume ownership or attachment is not verified")
            boot.append(volume_id)
        elif deleting and dot:
            raise HTTPException(409, "Refusing to auto-delete an unknown attached volume")
    if len(boot) != 1 or (row.boot_volume_id is not None and boot[0] != row.boot_volume_id):
        raise HTTPException(409, "Exactly one original owned boot volume must be observed")
    return boot[0]


async def settle_missing_server(row, conn):
    row.capability_hash = None
    if row.boot_volume_id is None:
        row.status, row.error_code = "deleting", "provider_boot_volume_unknown"
        return  # Missing Nova does not identify or prove absence of its old root.
    try:
        volume = await run_blocking(conn.block_storage.get_volume, row.boot_volume_id)
    except Exception as exc:
        if getattr(exc, "status_code", None) == 404:
            row.status, row.error_code = "deleted", None
            return
        raise HTTPException(502, "Provider boot volume observation unavailable") from None
    if volume is None:
        raise HTTPException(502, "Provider did not prove boot volume presence or absence")
    row.status, row.error_code = "deleting", "provider_boot_volume_pending"


async def dispose_prepared_volume(session, row, actor, conn, *, allow_delete=False):
    """Only positively owned, unattached settled roots admit one ordinary DELETE."""
    state = preparation(row)
    row.capability_hash = None
    row.status = "deleting"
    if state["phase"] == "volume_not_attempted":
        preparation_update(row, terminal=True, delete_phase="absent", delete_ready=False)
        row.status, row.error_code = "deleted", None
        await session.commit()
        return
    try:
        volume = await run_blocking(get_prepared_volume, conn, row)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(502, "Provider prepared volume observation unavailable") from None
    if volume is None:
        if row.boot_volume_id:
            preparation_update(row, terminal=True, delete_phase="absent", delete_ready=False)
            row.status, row.error_code = "deleted", None
        else:
            row.error_code = "provider_volume_create_uncertain"
        await session.commit()
        return
    row.boot_volume_id = str(value(volume, "id"))
    status = str(value(volume, "status", "UNKNOWN")).lower()
    preparation_update(
        row,
        delete_ready=status in ("available", "error") and not value(volume, "attachments", []),
    )
    if state.get("delete_phase") == "uncertain":
        row.error_code = "provider_volume_delete_uncertain"
        await session.commit()
        return  # A lost DELETE is settled by GET only, never another DELETE.
    if status not in ("available", "error") or value(volume, "attachments", []):
        row.error_code = "provider_boot_volume_pending"
        await session.commit()
        return
    if not allow_delete or actor is None:
        row.error_code = "provider_boot_volume_pending"
        await session.commit()
        return
    await fresh_instance_controller(actor, conn, row)  # Fresh ownership/action fence after the slow read.
    before = {**intent_snapshot(row), "error_code": "provider_boot_volume_pending"}
    preparation_update(row, delete_phase="uncertain")
    row.error_code = "provider_volume_delete_uncertain"
    intent = intent_snapshot(row)
    await session.commit()
    await preparation_refence(session, row, unsent=(intent, before))
    if row.status != "deleting" or preparation(row).get("delete_phase") != "uncertain":
        return
    volume = await run_blocking(get_prepared_volume, conn, row)
    if volume is None:
        preparation_update(row, terminal=True, delete_phase="absent", delete_ready=False)
        row.status, row.error_code = "deleted", None
        await session.commit()
        return
    if str(value(volume, "status", "")).lower() not in ("available", "error") or value(volume, "attachments", []):
        preparation_update(row, delete_phase="not_attempted", delete_ready=False)
        await session.commit()
        return
    try:
        await fresh_instance_controller(actor, conn, row)
    except HTTPException:
        preparation_update(row, delete_phase="not_attempted")
        await session.commit()
        raise
    # The prior durable intent remains uncertain on every failed response; no replay.
    with suppress(Exception):
        await run_blocking(conn.block_storage.delete_volume, row.boot_volume_id)
    await session.commit()


def create_not_attempted(row):
    """Only durable pre-allocation failures prove no provider create was issued."""
    state = preparation(row)
    if state:
        return state["phase"] == "volume_not_attempted" and row.status == "error"
    return (
        row.status == "error"
        and row.server_id is None
        and row.boot_volume_id is None
        and row.capability_hash is None
        and row.error_code
        in {
            "create_authority_revoked",
            "create_bootstrap_expired",
            "create_bootstrap_input_limit",
            "create_inputs_changed",
        }
    )


async def reconcile(session, row, conn, actor=None, settings=None):
    if row.status == "deleted":
        return
    state = preparation(row)
    if state and state["phase"] not in ("nova_create_uncertain", "nova_observed"):
        if row.status == "deleting":
            await dispose_prepared_volume(session, row, actor, conn)
        else:
            await advance_prepared_boot(session, row, actor, conn, settings)
        return  # Observation-only continuation; never use a row after its commit.
    if create_not_attempted(row):
        return
    try:
        server = await run_blocking(exact_server, conn, row)
    except HTTPException:
        raise
    except Exception as exc:
        # SDK not-found may be raised rather than returned, but arbitrary failures
        # must never be interpreted as absence or authorize recreation.
        if getattr(exc, "status_code", None) == 404 and row.server_id:
            server = None
        else:
            raise HTTPException(502, "Provider instance observation unavailable") from None
    if server is None:
        if row.status == "deleting" and row.server_id:
            if state:
                await dispose_prepared_volume(session, row, actor, conn)
                return
            else:
                await settle_missing_server(row, conn)
        elif row.server_id:
            row.status = "error"
            row.error_code = "provider_instance_missing"
            row.capability_hash = None
        # An unobserved uncertain create is never declared absent or retried.
    else:
        row.server_id = str(value(server, "id"))
        if state:
            preparation_update(row, phase="nova_observed")
        status = str(value(server, "status", "UNKNOWN")).upper()
        row.provider_status = status[:32]
        if status not in ("BUILD", "DELETED", "ERROR"):
            try:
                row.boot_volume_id = await run_blocking(inspect_boot_volume, conn, row, server)
            except HTTPException:
                raise
            except Exception:
                raise HTTPException(502, "Provider boot volume observation unavailable") from None
        if status == "ERROR":
            row.error_code = "provider_instance_error"
            if row.status not in {"deleting", "stopping"}:
                row.status = "error"
        elif row.status == "uncertain":
            row.status, row.error_code = "booting", None
        elif row.status == "stopping" and status == "SHUTOFF":
            row.status = "stopped"
        elif row.status == "shelved" and status == "ACTIVE":
            # Someone unshelved the server outside the Hub; the lifecycle must not stay shelved.
            from palimpsest_hub.services import instance_lifecycle as lifecycle

            if row.spec_json.get("lifecycle") == "dev" and not lifecycle.restorable(row):
                row.status, row.error_code = "error", "resume_state_missing"
            else:
                row.status = "resumed"
            await lifecycle.mark_resumed(session, row.id)
        elif row.status == "stopped" and status == "ACTIVE":
            # Powered on outside `resume`, or by a `resume` whose wait for ACTIVE failed: a dev guest
            # restores itself on boot and must be able to report. A service instance stays `stopped`.
            from palimpsest_hub.services import instance_lifecycle as lifecycle

            if await lifecycle.mark_started(session, row):
                row.status = "resumed"
        elif (
            row.status == "resumed"
            and status == "ACTIVE"
            and row.spec_json.get("lifecycle") == "dev"
            and not (value(server, "task_state") or value(server, "OS-EXT-STS:task_state"))
        ):
            # Old no-probe runners could leave a row awaiting a report that can never arrive.
            from palimpsest_hub.services import instance_lifecycle as lifecycle

            if not lifecycle.restorable(row):
                row.status, row.error_code = "error", "resume_state_missing"
        # ACTIVE is provider state, never proof of guest readiness.
    if row.status == "booting" and aware(row.capability_expires_at) <= datetime.now(UTC):
        row.status, row.error_code = "error", "bootstrap_expired"
        row.capability_hash = None
    row.updated_at = datetime.now(UTC)
    await session.commit()


async def observe(factory, actor, conn, instance_id, settings=None):
    project = request_project(actor, conn)
    admitted = False
    try:
        async with sql_mutex(
            factory, "build-api:instance:" + instance_id, wait_seconds=INSTANCE_MUTEX_WAIT_SECONDS
        ) as session:
            admitted = True
            row = await owned(session, instance_id, project, actor["user_id"])
            await reconcile(session, row, conn, actor, settings)
            return projection(row)
    except MutexBusy:
        if admitted:
            # Reconciliation already ran: a body timeout must not become a successful stale read.
            raise
        # A busy read returns committed state only; it must not reconcile or write.
        async with factory() as session:
            return projection(await owned(session, instance_id, project, actor["user_id"]))


async def advance(factory, actor, conn, instance_id, request, settings):
    project = request_project(actor, conn)
    async with mutation_mutex(factory, actor, conn, instance_id) as session:
        row = await owned(session, instance_id, project, actor["user_id"])
        if row.request_id != request["request_id"] or row.boot_volume_id != request["boot_volume_id"]:
            raise HTTPException(409, "Advance does not match the original request and prepared boot volume")
        state = preparation(row)
        if state is None:
            raise HTTPException(409, "Legacy instances cannot advance provider creation")
        if request["operation"] == "create-server":
            if actor.get("user_id") != row.created_by:
                raise HTTPException(403, "Only the original instance subject can advance its accepted intent")
            await fresh_writer(actor, conn)
            if (
                row.status != "booting"
                or state.get("terminal")
                or state["phase"] != "nova_not_attempted"
                or server_create_attempted(row) is not False
            ):
                raise HTTPException(409, "Instance has no unattempted ready server creation intent")
            await advance_prepared_boot(session, row, actor, conn, settings, allocate=True, launch=True)
        else:
            await fresh_instance_controller(actor, conn, row)
            if row.status != "deleting":
                raise HTTPException(409, "Volume disposal requires the original explicit deletion intent")
            attempted = server_create_attempted(row)
            if attempted is None:
                raise HTTPException(409, "Unknown server attempt history cannot authorize volume disposal")
            if attempted is True:
                if row.server_id is None:
                    raise HTTPException(409, "Unknown server creation cannot authorize volume disposal")
                try:
                    server = await run_blocking(exact_server, conn, row)
                except Exception as exc:
                    if getattr(exc, "status_code", None) == 404:
                        server = None
                    elif isinstance(exc, HTTPException):
                        raise
                    else:
                        raise HTTPException(502, "Provider instance observation unavailable") from None
                if server is not None:
                    raise HTTPException(409, "Owned provider server must be absent before volume disposal")
            await dispose_prepared_volume(session, row, actor, conn, allow_delete=True)
        return projection(row)


async def action(factory, actor, conn, instance_id, operation):
    project = request_project(actor, conn)
    async with mutation_mutex(factory, actor, conn, instance_id) as session:
        row = await owned(session, instance_id, project, actor["user_id"])
        await fresh_instance_controller(actor, conn, row)
        if row.status == "deleted":
            return projection(row)
        if row.status == "deleting" and operation == "stop":
            raise HTTPException(409, "Cannot stop an instance with a pending deletion")
        if create_not_attempted(row):
            if operation != "delete":
                raise HTTPException(409, "Instance create was never attempted")
            # Retain the definite no-call reason through DELETE and future GET;
            # do not turn it into an ambiguous provider-create outcome.
            if preparation(row):
                preparation_update(row, terminal=True, delete_phase="absent", delete_ready=False)
            row.status = "deleted"
            from palimpsest_hub.services import instance_lifecycle as lifecycle

            await lifecycle.retire(session, row)
            row.updated_at = datetime.now(UTC)
            await session.commit()
            return projection(row)
        try:
            server = await run_blocking(exact_server, conn, row)
        except HTTPException:
            raise
        except Exception as exc:
            if getattr(exc, "status_code", None) == 404 and row.server_id:
                server = None
            else:
                raise HTTPException(502, "Provider instance observation unavailable") from None
        if operation == "delete":
            row.capability_hash = None
            from palimpsest_hub.services import instance_lifecycle as lifecycle

            if server is not None:
                try:
                    row.boot_volume_id = await run_blocking(inspect_boot_volume, conn, row, server, deleting=True)
                except HTTPException:
                    row.error_code = "provider_boot_volume_unknown"
                    await session.commit()
                    raise
                except Exception:
                    raise HTTPException(502, "Provider boot volume observation unavailable") from None
            # Unknown create outcome cannot be settled by an empty inventory race.
            if (
                server is None
                and preparation(row)
                and (row.server_id or preparation(row)["phase"] not in ("nova_create_uncertain", "nova_observed"))
            ):
                await lifecycle.retire(session, row)
                await dispose_prepared_volume(session, row, actor, conn)
                return projection(row)
            if server is None and row.server_id is None:
                row.status, row.error_code = "deleting", "provider_create_uncertain"
            elif server is None:
                await settle_missing_server(row, conn)
            else:
                row.server_id = str(value(server, "id"))
                row.status, row.error_code = "deleting", None
        else:
            if server is None:
                raise HTTPException(409, "Instance has no observed owned provider server")
            if row.status == "shelved":
                raise HTTPException(409, "Instance is shelved; resume it before stopping")
            row.status, row.error_code = "stopping", None
        if operation == "delete":
            await lifecycle.retire(session, row)
        row.updated_at = datetime.now(UTC)
        await session.commit()  # Durable lifecycle intent before effect.
    if server is not None:
        # A worker tick cannot start a provider wait after this durable stopping/deleting intent.
        # An owner may still resume an already-SHUTOFF stopping row and wait for power-on; this
        # post-intent fence stays unbounded and the API handler returns 503 if its lock wait expires.
        async with sql_mutex(factory, "build-api:instance:" + instance_id) as session:
            row = await owned(session, instance_id, project, actor["user_id"])
            if operation == "stop" and row.status != "stopping":
                return projection(row)
            try:
                await fresh_instance_controller(actor, conn, row)
                current = await run_blocking(exact_server, conn, row)
                if current is not None:
                    if operation == "delete":
                        boot_volume_id = await run_blocking(inspect_boot_volume, conn, row, current, deleting=True)
                        if boot_volume_id != row.boot_volume_id:
                            raise HTTPException(
                                409, "Boot volume appeared after deletion intent; retry to bind it durably"
                            )
                        await fresh_instance_controller(actor, conn, row)
                        await run_blocking(conn.compute.delete_server, value(current, "id"), ignore_missing=False)
                    elif str(value(current, "status", "")).upper() != "SHUTOFF":
                        await fresh_instance_controller(actor, conn, row)
                        await run_blocking(conn.compute.stop_server, value(current, "id"))
            except HTTPException:
                raise
            except Exception:
                row.error_code = "provider_" + operation + "_uncertain"
            row.updated_at = datetime.now(UTC)
            await session.commit()
            return projection(row)
    return projection(row)


def capability(row, supplied):
    actual = hashlib.sha256(supplied.encode()).hexdigest()
    if (
        not row.capability_hash
        or not hmac.compare_digest(actual, row.capability_hash)
        or aware(row.capability_expires_at) <= datetime.now(UTC)
        or row.status in ("deleting", "deleted")
    ):
        raise HTTPException(404, "Bootstrap capability not found or expired")


def result_capability(row, supplied) -> bool:
    """`capability` for the first-result endpoint. True: only an identical replay may be answered.

    An `oci-root` guest records its result before sending it and repeats the same bytes until it
    sees the 204. When that reply is lost and the next attempt arrives after the capability
    expired, the row already holds the result and says `ready`, while a 404 would make the guest
    stop the workload. For that one case the expiry alone does not refuse the request: the token
    must still be the row's, the row must not be deleted, and the caller must then compare the
    body with the stored result and change nothing. Every other mode and case is `capability`.
    """
    try:
        capability(row, supplied)
        return False
    except HTTPException:
        if (
            oci_root.projected(row.spec_json) != oci_root.OCI_ROOT
            or row.result_json is None
            or not row.capability_hash
            or not hmac.compare_digest(hashlib.sha256(supplied.encode()).hexdigest(), row.capability_hash)
            or row.status in ("deleting", "deleted")
        ):
            raise
        return True


def restart_capability(row, supplied):
    """The long-lived, restart-status-only guest capability of a running instance."""
    expected = row.spec_json.get("restart_capability_hash")
    actual = hashlib.sha256(supplied.encode()).hexdigest()
    if not expected or not hmac.compare_digest(actual, expected) or row.status in ("deleting", "deleted"):
        raise HTTPException(404, "Restart status capability not found")
