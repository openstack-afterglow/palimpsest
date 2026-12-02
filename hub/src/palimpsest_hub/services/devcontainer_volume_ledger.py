"""SQL-only volume intents. Caller holds the admission/effect fence and commits before effects."""

from __future__ import annotations

from dataclasses import asdict
from uuid import uuid4

from palimpsest_local.hub_volume_selectors import VolumeSelectorError, check_selector_limits, normalize_selectors
from sqlalchemy import select

from palimpsest_hub.devcontainer_volume_models import (
    DevcontainerVolume,
    VolumeAttachment,
    VolumeEffect,
    VolumeLaunch,
    VolumeQuota,
)
from palimpsest_hub.instance_models import PalimpsestHubInstance
from palimpsest_hub.models import exact_identity
from palimpsest_hub.services.devcontainer import VOLUME_POLICY_VERSION, MountIntent, digest_json


class VolumeConflict(ValueError):
    """The request or effect cannot replay against the bound intent."""


def _owner(model, project_id, owner_user_id):
    return (exact_identity(model.project_id, project_id), exact_identity(model.owner_user_id, owner_user_id))


async def owned_volume(session, volume_id, *, project_id, owner_user_id):
    return await session.scalar(
        select(DevcontainerVolume).where(
            DevcontainerVolume.id == volume_id, *_owner(DevcontainerVolume, project_id, owner_user_id)
        )
    )


async def stage_launch(
    session,
    *,
    project_id,
    owner_user_id,
    request_id,
    request_digest,
    job_id,
    profile_digest,
    mounts: tuple[MountIntent, ...],
    selectors: dict,
):
    """Seal the ordered plan and preassign each create ID, with its quota debit, in one transaction."""
    selectors = normalize_selectors(selectors)
    check_selector_limits(selectors, {mount.source for mount in mounts})
    if len(mounts) != len(selectors):
        raise VolumeConflict("The sealed plan has duplicate volume slots")
    plan = [asdict(mount) for mount in mounts]
    seal = digest_json(
        {
            "project_id": project_id,
            "owner_user_id": owner_user_id,
            "request_id": request_id,
            "request_digest": request_digest,
            "job_id": job_id,
            "profile_digest": profile_digest,
            "version": VOLUME_POLICY_VERSION,
            "mounts": plan,
            "selectors": selectors,
        }
    )
    launch = await session.scalar(
        select(VolumeLaunch).where(
            VolumeLaunch.request_id == request_id, *_owner(VolumeLaunch, project_id, owner_user_id)
        )
    )
    if launch is not None:
        if (launch.request_digest, launch.job_id, launch.profile_digest, launch.mounts, launch.selectors) != (
            seal,
            job_id,
            profile_digest,
            plan,
            selectors,
        ):
            raise VolumeConflict("Launch request already binds another volume intent")
        return launch, False
    if any(selector.get("create", {}).get("backend") == "manila" for selector in selectors.values()):
        raise VolumeSelectorError(
            "Manila create requires a qualified count rule", code="volume_backend_unavailable", status=503
        )
    owner = {"project_id": project_id, "owner_user_id": owner_user_id}
    launch = VolumeLaunch(
        id=str(uuid4()),
        **owner,
        request_id=request_id,
        request_digest=seal,
        instance_request_digest=request_digest,
        job_id=job_id,
        profile_digest=profile_digest,
        policy_version=VOLUME_POLICY_VERSION,
        mounts=plan,
        selectors=selectors,
    )
    session.add(launch)
    await session.flush()
    creates = [
        DevcontainerVolume(
            id=str(uuid4()),
            **owner,
            launch_id=launch.id,
            create_alias=alias,
            origin="hub-created",
            state="provisioning",
            **selector["create"],
        )
        for alias, selector in selectors.items()
        if "create" in selector
    ]
    session.add_all(creates)
    await session.flush()
    session.add_all(
        VolumeQuota(volume_id=volume.id, **owner, backend=volume.backend, size_gib=volume.size_gib)
        for volume in creates
    )
    await session.flush()
    return launch, True


async def stage_attachment(session, launch, *, instance_id, alias, volume_id):
    """Record one resolved volume for an exact owner's job slot; never replace the binding."""
    project_id, owner_user_id = launch.project_id, launch.owner_user_id
    instance = await session.get(PalimpsestHubInstance, instance_id)
    volume = await owned_volume(session, volume_id, project_id=project_id, owner_user_id=owner_user_id)
    if (
        instance is None
        or volume is None
        or instance.project_id != project_id
        or instance.created_by != owner_user_id
        or instance.request_id != launch.request_id
        or instance.request_digest != launch.instance_request_digest
        or instance.spec_json.get("image_job_id") != launch.job_id
        or alias not in launch.selectors
    ):
        raise VolumeConflict("Volume slot cannot bind this instance and owner")
    selector = launch.selectors[alias]
    if "volume_id" in selector:
        selected = volume.provider_id if volume.backend == "cinder" else volume.id
        if selected != selector["volume_id"]:
            raise VolumeConflict("Resolved volume is not the selected ID")
    elif volume.launch_id != launch.id or volume.create_alias != alias:
        raise VolumeConflict("Created volume does not bind this launch slot")
    ordinal, mount = next((index, item) for index, item in enumerate(launch.mounts) if item["source"] == alias)
    mode = "ro" if mount["readonly"] else "rw"
    row = await session.scalar(
        select(VolumeAttachment).where(
            VolumeAttachment.instance_id == instance_id,
            VolumeAttachment.alias == alias,
        )
    )
    if row is not None:
        if (row.project_id, row.owner_user_id, row.launch_id, row.volume_id, row.ordinal, row.target, row.mode) != (
            project_id,
            owner_user_id,
            launch.id,
            volume_id,
            ordinal,
            mount["target"],
            mode,
        ):
            raise VolumeConflict("Volume slot already binds another immutable selection")
        return row, False
    if await session.get(VolumeAttachment, (instance_id, volume_id)) is not None:
        raise VolumeConflict("Volume already binds another slot on this instance")
    row = VolumeAttachment(
        project_id=project_id,
        owner_user_id=owner_user_id,
        instance_id=instance_id,
        volume_id=volume_id,
        launch_id=launch.id,
        alias=alias,
        ordinal=ordinal,
        target=mount["target"],
        mode=mode,
    )
    session.add(row)
    await session.flush()
    return row, True


async def stage_effect(
    session,
    *,
    project_id,
    owner_user_id,
    operation_id,
    volume_id,
    instance_id,
    operation,
    generation,
    fence_epoch,
    intent_digest,
):
    """Return exact replay without issuing an effect, or persist the next generation's intent."""
    volume = await owned_volume(session, volume_id, project_id=project_id, owner_user_id=owner_user_id)
    if volume is None:
        raise VolumeConflict("Volume effect has no exact owner binding")
    if instance_id is None and operation not in ("create", "delete"):
        raise VolumeConflict("Volume effect has no exact attachment binding")
    if instance_id is not None:
        attachment = await session.get(VolumeAttachment, (instance_id, volume_id))
        if attachment is None or (attachment.project_id, attachment.owner_user_id) != (project_id, owner_user_id):
            raise VolumeConflict("Volume effect has no exact attachment binding")
    sealed = {
        "project_id": project_id,
        "owner_user_id": owner_user_id,
        "volume_id": volume_id,
        "instance_id": instance_id,
        "operation": operation,
        "generation": generation,
        "fence_epoch": fence_epoch,
        "intent_digest": intent_digest,
    }
    old = await session.get(VolumeEffect, operation_id)
    if old is not None:
        if any(getattr(old, key) != value for key, value in sealed.items()):
            raise VolumeConflict("Operation ID already binds another volume effect")
        return old, False
    if generation != volume.generation + 1 or fence_epoch < 1:
        raise VolumeConflict("Volume effect generation or fence is stale")
    if volume.generation:
        previous = await session.scalar(
            select(VolumeEffect).where(
                VolumeEffect.volume_id == volume_id,
                VolumeEffect.generation == volume.generation,
                *_owner(VolumeEffect, project_id, owner_user_id),
            )
        )
        if previous is None or previous.state not in ("complete", "failed") or fence_epoch < previous.fence_epoch:
            raise VolumeConflict("Previous volume effect is unresolved or fence is stale")
    row = VolumeEffect(operation_id=operation_id, **sealed)
    volume.generation = generation
    session.add(row)
    await session.flush()
    return row, True
