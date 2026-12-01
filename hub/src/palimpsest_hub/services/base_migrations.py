"""Hub-owned assessment, immutable publication and per-operation risk admission."""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import UUID, uuid4

from fastapi import HTTPException
from palimpsest_local import base_migration as structure
from palimpsest_local.base_migration_acknowledgement import (
    AdmissionChecks,
    CompatibilityAcknowledgement,
    LaunchTarget,
    MigrationBase,
    MigrationImage,
    MigrationPair,
    MigrationReport,
    Outcome,
    decide_migration,
)
from sqlalchemy import delete, func, select

from palimpsest_hub.config import get_settings
from palimpsest_hub.image_models import PalimpsestHubPublishedImage
from palimpsest_hub.migration_models import (
    ImageOrigin,
    MigrationAudit,
    MigrationCheck,
    MigrationInspection,
    MigrationRecord,
)
from palimpsest_hub.models import exact_identity
from palimpsest_hub.services import migration_inspection, published_images
from palimpsest_hub.services.migration_payloads import (
    PayloadStamp,
    pin_launch_payloads,
    recheck_launch_payloads,
    verify_payloads,
)
from palimpsest_hub.services.worker_leases import MutexBusy, run_blocking, sql_mutex

_ROLES = ("existing_image", "old_base", "new_base")
_VERDICTS = ("clean", "conflict", "incomplete")
_POLICY = "amd64-openstack-ubuntu-lts-v1"
_CHECK_TTL = timedelta(minutes=30)
_RATE_WINDOW = timedelta(minutes=1)
_SLOT_TTL = timedelta(minutes=3)
_CHECK_MUTEX = "build-api:base-migration-inspection"
_BODY_LIMIT = migration_inspection.MAX_OUTPUT + 64 * 1024
# These are separate from publication and VM quotas, and apply across API replicas.
_SCOPE_LIMITS = ((120, 4, 192, 48 << 20), (12, 2, 24, 16 << 20), (6, 1, 8, 8 << 20))


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _scope(actor):
    return {"project": actor["project_id"], "user": actor["user_id"], "key": actor.get("key_id")}


def _can_read(actor):
    if not actor:
        return False
    if actor.get("actor_type") == "image-key":
        return "images:read" in actor.get("image_actions", ()) and "images:migration_read" in actor.get(
            "migration_actions", ()
        )
    return {"packages:read", "images:migration_read"} <= set(actor.get("package_actions", ()))


def _capacity():
    return HTTPException(429, "Migration inspection capacity unavailable", headers={"Retry-After": "5"})


def _changed():
    return HTTPException(409, "Migration report or publication binding is stale or invalid")


def _unavailable():
    return HTTPException(404, "Migration report or input not found")


def _seal_scope(actor, pins, bindings):
    return {
        "scope": _scope(actor),
        "pins": pins,
        "storage_bindings": bindings,
        "policy": _POLICY,
        "reader": migration_inspection.READER_VERSION,
        "byte_budget": _byte_budget(),
    }


def _pin_fields(pins):
    return {
        key: value
        for role, pin in zip(_ROLES, pins, strict=True)
        for key, value in ((role + "_id", pin["id"]), (role + "_manifest_digest", pin["digest"]))
    }


def _request_pins(request):
    return [{"id": request[role + "_id"], "digest": request[role + "_manifest_digest"]} for role in _ROLES]


def _marker(seal):
    report = seal["report"]
    return {
        "report_digest": seal["digest"],
        "comparison_verdict": report["verdict"],
        "effective_risk_verdict": report["effective_risk_verdict"],
    }


def _valid_seal(seal):
    try:
        report = seal["report"]
        return (
            seal["policy"] == _POLICY
            and seal["reader"] == migration_inspection.READER_VERSION
            and len(seal["pins"]) == len(_ROLES)
            and len(seal["storage_bindings"]) == len(_ROLES)
            and report["schema"] == structure.SCHEMA
            and report["statement"] == structure.STATEMENT
            and report["root_admitted"] is True
            and report["verdict"] in _VERDICTS
            and report["effective_risk_verdict"] in _VERDICTS
            and type(report["inputs_complete"]) is bool
            and (report["inputs_complete"] or report["verdict"] == "incomplete")
            and report["requires_risk_acknowledgement"] is (report["verdict"] != "clean")
            and all(report[key] == value for key, value in _pin_fields(seal["pins"]).items())
            and structure.report_digest(report) == seal["digest"]
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


async def _binding(session, image):
    origin = await session.get(ImageOrigin, image.id)
    record = await session.get(MigrationRecord, image.id)
    if origin is None or origin.manifest_digest != image.manifest_digest:
        raise _changed()
    metadata = image.manifest_json.get("source", {}).get("metadata")
    marked = isinstance(metadata, dict) and "migration" in metadata
    if origin.kind != "migration":
        if (
            record is not None
            or origin.kind not in ("ordinary", "legacy", "extension", "composition", "devcontainer")
            or (marked and origin.kind != "legacy")
            or (origin.kind in ("extension", "composition")) != bool(origin.base_id and origin.base_digest)
        ):
            raise _changed()
        return None
    if (
        not marked
        or record is None
        or record.manifest_digest != image.manifest_digest
        or not _valid_seal(record.seal)
        or metadata["migration"] != _marker(record.seal)
        or {"id": origin.base_id, "digest": origin.base_digest} != record.seal["pins"][2]
    ):
        raise _changed()
    return record


async def require_extendable(session, image):
    origin = await session.get(ImageOrigin, image.id)
    if origin is not None and origin.kind == "devcontainer":
        raise HTTPException(409, "Managed devcontainer publications cannot be extended")
    record = await _binding(session, image)
    if record is not None and record.seal["report"]["effective_risk_verdict"] != "clean":
        raise HTTPException(409, "Non-clean managed migrations cannot be extended")


async def _read_rows(session, actor, pins):
    rows = []
    for pin in pins:
        row = await session.get(PalimpsestHubPublishedImage, pin["id"])
        if row is None or not published_images.image_readable(row, actor):
            raise _unavailable()
        if row.manifest_digest != pin["digest"]:
            raise _changed()
        rows.append(row)
    return rows


async def migration_summary(session, row, actor):
    record = await _binding(session, row)
    if record is None or not _can_read(actor):
        return None
    try:
        await _read_rows(session, actor, record.seal["pins"])
    except HTTPException as error:
        if error.status_code != 404:
            raise
        return None
    report = record.seal["report"]
    return {
        "report_id": record.check_id,
        "report_digest": record.seal["digest"],
        "comparison_verdict": report["verdict"],
        "verdict": report["effective_risk_verdict"],
        "requires_risk_acknowledgement": report["effective_risk_verdict"] != "clean",
        "original_image_id": report["existing_image_id"],
        "original_image_manifest_digest": report["existing_image_manifest_digest"],
        "package_state_conflict": report["counts"]["package_state_conflict"],
        **{
            key: report[key]
            for key in (
                "statement",
                "inherited_risks",
                "coverage",
                "findings_truncated",
                "inputs_complete",
                "old_base_os",
                "new_base_os",
                "os_release_changed",
            )
        },
    }


def _layer_pins(items):
    return [(item["digest"], item["size_bytes"]) for item in items]


def _byte_budget():
    settings = get_settings()
    return min(settings.palimpsest_hub_max_blob_bytes, settings.palimpsest_hub_migration_max_input_bytes)


def _bounded(images):
    # Count occurrences, not digest deduplication: separate namespaces may each be hashed.
    if sum(item["size_bytes"] for image in images for item in image["manifest"]["layers"]) > _byte_budget():
        raise HTTPException(413, "Migration inputs exceed the stored byte budget")


def _pair(images):
    current, old, new = images

    def os_fields(image):
        return [image["manifest"][key] for key in ("os_family", "os_version", "platform")]

    return MigrationPair(
        MigrationImage(*os_fields(current)),
        MigrationBase(
            *os_fields(old), old["manifest_digest"], tuple(d for d, _ in _layer_pins(old["manifest"]["layers"]))
        ),
        MigrationBase(
            *os_fields(new), new["manifest_digest"], tuple(d for d, _ in _layer_pins(new["manifest"]["layers"]))
        ),
    )


def _checks():
    # Called after the corresponding hard checks in this service and its authorized
    # publication/native caller. No request values populate these facts.
    return AdmissionChecks(
        authenticated=True,
        authorized=True,
        ownership_valid=True,
        visibility_valid=True,
        integrity_valid=True,
        quota_available=True,
        oci_root_prefix_valid=True,
        recorded_base_matches=True,
        report_verified=True,
    )


async def _resolve_inputs(session, actor, pins):
    rows = await _read_rows(session, actor, pins)
    images = [await published_images.image_value(session, row, internal=True) for row in rows]
    if any(
        isinstance(metadata := image["manifest"]["source"].get("metadata"), dict) and "composition" in metadata
        for image in images
    ):
        raise HTTPException(422, "Managed compositions cannot be migrated")
    current, old, new = [image["manifest"] for image in images]
    if any(item["mode"] != "oci-root" for item in (current, old, new)):
        raise HTTPException(422, "Migration requires three oci-root images")
    old_layers = old["layers"]
    if _layer_pins(current["layers"][: len(old_layers)]) != _layer_pins(old_layers):
        raise HTTPException(422, "Recorded old base is not the exact ordered payload prefix")
    kept = current["layers"][len(old_layers) :]
    if len(new["layers"]) + len(kept) > 128:
        raise HTTPException(422, "Migrated stack exceeds the publication layer limit")
    sizes = {}
    for digest, size in _layer_pins([*current["layers"], *old_layers, *new["layers"]]):
        if sizes.setdefault(digest, size) != size:
            raise _changed()
    records = [await _binding(session, row) for row in rows]
    if records[0] is not None and records[0].seal["pins"][2] != pins[1]:
        raise HTTPException(422, "Managed migration requires its exact recorded replacement base")
    pair = _pair(images)
    # Reuse the pure policy for the supported OS/platform/no-op matrix. A clean
    # synthetic report is used only for early refusal, never for admission.
    product_check = decide_migration(
        report=MigrationReport(
            verdict="clean",
            digest="sha256:" + "0" * 64,
            inputs_complete=True,
            root_admitted=True,
            existing_risk=None,
            new_base_risk=None,
        ),
        pair=pair,
        checks=_checks(),
        action="create-combination",
        operation_id="precheck",
        is_extension=False,
    )
    if product_check.outcome is Outcome.REFUSE:
        raise HTTPException(422, {"reason": product_check.reason})
    inherited = [
        {
            "role": _ROLES[index],
            "publication_id": pins[index]["id"],
            "manifest_digest": pins[index]["digest"],
            "report_digest": records[index].seal["digest"],
            "verdict": records[index].seal["report"]["effective_risk_verdict"],
        }
        for index in (0, 2)
        if records[index] is not None
    ]
    return rows, images, pair, {"old_base": old_layers, "new_base": new["layers"], "kept": kept}, inherited


def _project(check_id, seal):
    if not _valid_seal(seal):
        raise _changed()
    effective = seal["report"]["effective_risk_verdict"]
    return {
        "id": check_id,
        "report_digest": seal["digest"],
        "report": seal["report"],
        "effective_verdict": effective,
        "requires_risk_acknowledgement": effective != "clean",
        **_pin_fields(seal["pins"]),
    }


def _filters(table, actor, index):
    if index == 1:
        return (exact_identity(table.project, actor["project_id"]),)
    if index == 2:
        return (exact_identity(table.owner, actor["user_id"]),)
    return ()


@asynccontextmanager
async def _fence(factory):
    try:
        async with sql_mutex(factory, _CHECK_MUTEX, wait_seconds=0) as session:
            yield session
    except MutexBusy:
        raise _capacity() from None


async def _reserve(factory, actor, key):
    async with _fence(factory) as session:
        now = _now()
        await session.execute(delete(MigrationCheck).where(MigrationCheck.expires_at <= now))
        history = MigrationInspection.started_at > now - _RATE_WINDOW
        active = MigrationInspection.active_until > now
        await session.execute(
            delete(MigrationInspection).where(~history, ~active | MigrationInspection.active_until.is_(None))
        )
        cached = await session.scalar(select(MigrationCheck).where(MigrationCheck.key == key))
        for index, (rate, slots, _, _) in enumerate(_SCOPE_LIMITS):
            filters = _filters(MigrationInspection, actor, index)
            if (
                await session.scalar(select(func.count()).select_from(MigrationInspection).where(history, *filters))
                >= rate
            ):
                raise _capacity()
            if (
                cached is None
                and await session.scalar(select(func.count()).select_from(MigrationInspection).where(active, *filters))
                >= slots
            ):
                raise _capacity()
        if cached is None and await session.scalar(
            select(MigrationInspection.id).where(MigrationInspection.key == key, active).limit(1)
        ):
            raise _capacity()
        attempt = MigrationInspection(
            id=str(uuid4()),
            owner=actor["user_id"],
            project=actor["project_id"],
            key=key,
            started_at=now,
            active_until=now + _SLOT_TTL if cached is None else None,
        )
        session.add(attempt)
        await session.commit()
        return attempt.id, (cached.id, cached.seal) if cached is not None else None


async def _release(factory, identity):
    async with factory() as session:
        row = await session.get(MigrationInspection, identity)
        if row is not None:
            row.active_until = None
            await session.commit()


async def _store_check(factory, actor, attempt_id, key, seal, size):
    async with _fence(factory) as session:
        attempt = await session.get(MigrationInspection, attempt_id)
        now = _now()
        if attempt is None or attempt.active_until is None or attempt.active_until <= now:
            raise _capacity()
        for index, (_, _, count_limit, byte_limit) in enumerate(_SCOPE_LIMITS):
            count, total = (
                await session.execute(
                    select(func.count(), func.coalesce(func.sum(MigrationCheck.size_bytes), 0)).where(
                        MigrationCheck.expires_at > now, *_filters(MigrationCheck, actor, index)
                    )
                )
            ).one()
            if count >= count_limit or total + size > byte_limit:
                raise _capacity()
        check_id = str(uuid4())
        session.add(
            MigrationCheck(
                id=check_id,
                owner=actor["user_id"],
                project=actor["project_id"],
                key=key,
                seal=seal,
                size_bytes=size,
                expires_at=now + _CHECK_TTL,
            )
        )
        attempt.active_until = None
        await session.commit()
        return check_id


def _assess(store, images, specs):
    with TemporaryDirectory(prefix="plm-base-migration-") as temp:
        scratch = Path(temp)
        deadline = monotonic() + 85
        verify_payloads(
            store,
            images,
            scratch=scratch,
            retain={item["digest"] for items in specs.values() for item in items},
            deadline=deadline - 40,
        )
        return migration_inspection.inspect_payloads(scratch, specs, deadline)


def _migration_report(report, digest, inherited):
    risks = {item["role"]: item["verdict"] for item in inherited}
    return MigrationReport(
        verdict=report["verdict"],
        digest=digest,
        inputs_complete=report["inputs_complete"],
        root_admitted=report["root_admitted"],
        existing_risk=risks.get("existing_image"),
        new_base_risk=risks.get("new_base"),
    )


def _sealed(scope, pair, checked, inherited, specs):
    if not isinstance(checked, dict):
        raise HTTPException(503, "Migration inspector returned invalid evidence")
    pure = checked.get("report")
    coverage = checked.get("coverage")
    if (
        not isinstance(pure, dict)
        or pure.get("schema") != structure.SCHEMA
        or pure.get("statement") != structure.STATEMENT
        or pure.get("verdict") not in _VERDICTS
        or type(pure.get("inputs_complete")) is not bool
        or not isinstance(coverage, list)
        or len(coverage) > sum(map(len, specs.values()))
        or not isinstance(pure.get("counts"), dict)
        or set(pure["counts"]) != {"conflict", "incomplete", "notice", "package_state_conflict"}
        or any(type(count) is not int or count < 0 for count in pure["counts"].values())
        or not isinstance(pure.get("findings"), list)
        or len(pure["findings"]) > structure.MAX_FINDINGS + structure.MAX_NOTICES
        or not isinstance(pure.get("layers"), list)
        or [(item.get("index"), item.get("id")) for item in pure["layers"]]
        != [(index, item["id"]) for index, item in enumerate(specs["kept"])]
    ):
        raise HTTPException(503, "Migration inspector returned invalid evidence")
    report = {
        **pure,
        **_pin_fields(scope["pins"]),
        "root_admitted": True,
        "coverage": coverage,
        "inherited_risks": inherited,
        "os_release_changed": pair.existing_image.os_version != pair.new_base.os_version,
        **{
            role + "_os": {"family": image.os_family, "version": image.os_version}
            for role, image in zip(_ROLES, (pair.existing_image, pair.old_base, pair.new_base), strict=True)
        },
    }
    # Derive the effective verdict with the same core used at write and launch,
    # without creating an admission or acknowledging it.
    preliminary = decide_migration(
        report=_migration_report(report, structure.report_digest(report), inherited),
        pair=pair,
        checks=_checks(),
        action="create-combination",
        operation_id="inspection",
        is_extension=False,
    )
    if preliminary.effective_risk is None:
        raise HTTPException(503, "Migration inspector returned invalid evidence")
    report["effective_risk_verdict"] = preliminary.effective_risk
    seal = {**scope, "report": report, "digest": structure.report_digest(report)}
    if not _valid_seal(seal):
        raise HTTPException(503, "Migration inspector returned invalid evidence")
    return seal


async def check(factory, store, actor, request, *, recheck):
    pins = _request_pins(request)
    async with factory() as session:
        _, images, pair, specs, inherited = await _resolve_inputs(session, actor, pins)
        _bounded(images)
    scope = _seal_scope(actor, pins, [image["storage_binding"] for image in images])
    key = structure.report_digest(scope)
    attempt, cached = await _reserve(factory, actor, key)
    if cached is not None:
        if (
            not _valid_seal(cached[1])
            or any(cached[1].get(key) != value for key, value in scope.items())
            or cached[1]["report"].get("inherited_risks") != inherited
        ):
            raise _changed()
        return _project(*cached)
    try:
        try:
            checked = await run_blocking(_assess, store, images, specs)
        except migration_inspection.InspectionRefused as error:
            raise HTTPException(422, str(error)) from None
        except migration_inspection.InspectionCapacity:
            raise _capacity() from None
        await recheck()
        async with factory() as session:
            _, current, _, _, current_inherited = await _resolve_inputs(session, actor, pins)
            if current_inherited != inherited or [item["storage_binding"] for item in current] != [
                item["storage_binding"] for item in images
            ]:
                raise _changed()
        seal = _sealed(scope, pair, checked, inherited, specs)
        size = len(json.dumps(seal, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii"))
        if size > _BODY_LIMIT:
            raise _capacity()
        check_id = await _store_check(factory, actor, attempt, key, seal, size)
        return _project(check_id, seal)
    finally:
        await _release(factory, attempt)


async def _preview(session, actor, check_id):
    row = await session.get(MigrationCheck, check_id)
    if row is None or row.expires_at <= _now():
        raise _unavailable()
    if (row.owner, row.project) != (actor["user_id"], actor["project_id"]) or row.seal.get("scope") != _scope(actor):
        raise _unavailable()
    if not _valid_seal(row.seal) or row.key != structure.report_digest(
        _seal_scope(actor, row.seal["pins"], row.seal["storage_bindings"])
    ):
        raise _changed()
    return row


async def get_report(factory, actor, check_id):
    async with factory() as session:
        record = await session.scalar(select(MigrationRecord).where(MigrationRecord.check_id == check_id).limit(1))
        if record is not None:
            image = await session.get(PalimpsestHubPublishedImage, record.image_id)
            if image is None or await _binding(session, image) is None:
                raise _changed()
            seal = record.seal
        else:
            seal = (await _preview(session, actor, check_id)).seal
        await _read_rows(session, actor, seal["pins"])
        return _project(check_id, seal)


def _build_combination(images, specs, seal):
    new, existing = images[2]["manifest"], images[0]["manifest"]
    output = published_images.normalized(
        {
            **{key: new[key] for key in ("schema", "mode", "platform", "os_family", "os_version", "base_image_digest")},
            "runtime": existing["runtime"],
            "metadata": {},
            "source": {"kind": "local", "metadata": {"migration": _marker(seal)}},
            "layers": [
                {key: item[key] for key in ("digest", "size_bytes")} for item in (*specs["new_base"], *specs["kept"])
            ],
        }
    )
    kept_offset = len(specs["old_base"])
    slots = [
        {"publication_id": images[image_index]["id"], "ordinal": offset + index, "layer_id": item["id"]}
        for image_index, offset, role in ((2, 0, "new_base"), (0, kept_offset, "kept"))
        for index, item in enumerate(specs[role])
    ]
    return output, slots


def _decision(seal, pair, request, *, action, launch_target=None):
    report = seal["report"]
    risk = _migration_report(report, seal["digest"], report["inherited_risks"])
    acknowledgement = None
    if request.get("acknowledge_compatibility_risk") is True:
        acknowledgement = CompatibilityAcknowledgement(
            acknowledge_compatibility_risk=True,
            report_digest=request.get("report_digest"),
            old_base_manifest_digest=pair.old_base.manifest_digest,
            new_base_manifest_digest=pair.new_base.manifest_digest,
            action=action,
            operation_id=request["request_id"],
            launch_target=launch_target,
        )
    decision = decide_migration(
        report=risk,
        pair=pair,
        checks=_checks(),
        action=action,
        operation_id=request["request_id"],
        is_extension=False,
        acknowledgement=acknowledgement,
        restart_policy=request.get("restart_policy"),
        runtime_lane="amd64-openstack" if launch_target is not None else None,
        launch_target=launch_target,
    )
    if decision.effective_risk is not None and decision.effective_risk != report["effective_risk_verdict"]:
        raise _changed()
    if decision.outcome is not Outcome.ALLOW:
        raise HTTPException(409, {"reason": decision.reason, "report_digest": seal["digest"]})
    return decision


def _audit(session, actor, image_id, seal, request, decision, action, instance_id=None):
    session.add(
        MigrationAudit(
            id=str(uuid4()),
            image_id=image_id,
            project=actor["project_id"],
            actor=actor["user_id"],
            credential_id=actor.get("key_id"),
            operation_id=request["request_id"],
            instance_id=instance_id,
            action=action,
            report_digest=seal["digest"],
            reason=decision.reason,
        )
    )


async def _replay(session, actor, request, fingerprint):
    row = await session.scalar(
        select(PalimpsestHubPublishedImage).where(
            exact_identity(PalimpsestHubPublishedImage.project_id, actor["project_id"]),
            PalimpsestHubPublishedImage.request_id == request["request_id"],
        )
    )
    if row is None:
        return None
    record = await _binding(session, row)
    if (
        record is None
        or row.created_by != actor["user_id"]
        or record.request_fingerprint != fingerprint
        or not published_images.image_readable(row, actor)
    ):
        raise HTTPException(409, "Migration request_id conflicts")
    await _read_rows(session, actor, record.seal["pins"])
    return await published_images.image_value(session, row, actor=actor)


async def _reuse(session, actor, rows, specs, visibility):
    policies = {}
    for index, role in ((2, "new_base"), (0, "kept")):
        if not specs[role]:
            continue
        inherited = await published_images.image_reuse_policies(session, rows[index], actor, visibility)
        if inherited is None:
            raise _unavailable()
        for item in specs[role]:
            digest = item["digest"]
            policies[digest] = sorted(set(policies.get(digest, ())) | set(inherited[digest]))
    return policies


async def register(factory, store, actor, check_id, request, *, recheck):
    from palimpsest_hub.api.hub import _locked_blobs

    fingerprint = structure.report_digest({"actor": _scope(actor), "check_id": check_id, "request": request})
    await recheck()
    async with factory() as session:
        replay = await _replay(session, actor, request, fingerprint)
        if replay is not None:
            return replay
        preview = await _preview(session, actor, check_id)
        seal = preview.seal
        if request["report_digest"] != seal["digest"]:
            raise _changed()
        rows, images, pair, specs, inherited = await _resolve_inputs(session, actor, seal["pins"])
        if (
            inherited != seal["report"]["inherited_risks"]
            or [image["storage_binding"] for image in images] != seal["storage_bindings"]
        ):
            raise _changed()
        _bounded(images)
        await _reuse(session, actor, rows, specs, request["visibility"])
    output, slots = _build_combination(images, specs, seal)
    digests = {item["digest"] for image in images for item in image["manifest"]["layers"]}
    async with _locked_blobs(store, list(digests)):
        with TemporaryDirectory(prefix="plm-base-registration-") as temp:
            sources = await run_blocking(
                verify_payloads,
                store,
                images,
                scratch=Path(temp),
                retain={item["digest"] for item in output["layers"]},
                deadline=monotonic() + 60,
            )
            await recheck()
            async with sql_mutex(factory, published_images.IMAGE_MUTEX) as session:
                replay = await _replay(session, actor, request, fingerprint)
                if replay is not None:
                    return replay
                if (await _preview(session, actor, check_id)).seal != seal:
                    raise _changed()
                rows, current, pair, specs, inherited = await _resolve_inputs(session, actor, seal["pins"])
                if inherited != seal["report"]["inherited_risks"] or current != images:
                    raise _changed()
                policies = await _reuse(session, actor, rows, specs, request["visibility"])
                decision = None

                def admit():
                    nonlocal decision
                    decision = _decision(seal, pair, request, action="create-combination")

                row = await published_images.register_image(
                    session,
                    store,
                    actor,
                    request["request_id"],
                    request["name"],
                    output,
                    visibility=request["visibility"],
                    inherited_policies=policies,
                    managed=True,
                    source_base=(rows[2].id, rows[2].manifest_digest),
                    verified_sources=sources,
                    admit=admit,
                )
                session.add(
                    MigrationRecord(
                        image_id=row.id,
                        manifest_digest=row.manifest_digest,
                        check_id=check_id,
                        request_fingerprint=fingerprint,
                        seal=seal,
                        slots=slots,
                    )
                )
                await session.flush()
                _audit(session, actor, row.id, seal, request, decision, "create-combination")
                # Return the database's timestamp representation on first commit and replay.
                await session.refresh(row)
                result = await published_images.image_value(session, row, actor=actor)
                await session.commit()
                return result


@dataclass(frozen=True, slots=True)
class PreparedLaunch:
    image_id: str
    manifest_digest: str
    storage_binding: dict
    report_digest: str
    pair: MigrationPair
    stamps: dict[str, PayloadStamp]


async def _launch_binding(session, actor, published):
    row = await session.get(PalimpsestHubPublishedImage, published["id"])
    if (
        row is None
        or row.manifest_digest != published["manifest_digest"]
        or not published_images.image_readable(row, actor)
    ):
        raise _unavailable()
    if row.storage_binding_json != published["storage_binding"]:
        raise _changed()
    record = await _binding(session, row)
    if record is not None:
        if not _can_read(actor):
            raise HTTPException(403, "Image migration policy denied")
        if row.manifest_json != published["manifest"]:
            raise _changed()
    return row, record


async def prepare_launch(factory, store, actor, published):
    """Resolve immutable lineage and hash payloads without holding native admission."""
    async with factory() as session:
        row, record = await _launch_binding(session, actor, published)
        if record is None:
            return None
        seal = record.seal
        _, images, pair, specs, inherited = await _resolve_inputs(session, actor, seal["pins"])
        expected, slots = _build_combination(images, specs, seal)
        if expected != published["manifest"] or slots != record.slots or inherited != seal["report"]["inherited_risks"]:
            raise _changed()
        identity = (row.id, row.manifest_digest, row.storage_binding_json, seal["digest"])
    _bounded([published])
    # Allow startup overhead plus a bounded full read at 32 MiB/s for the admitted byte budget.
    deadline = monotonic() + 15 + _byte_budget() / (32 << 20)
    stamps = await run_blocking(pin_launch_payloads, store, published, deadline=deadline)
    return PreparedLaunch(*identity, pair, stamps)


async def admit_launch(session, store, actor, published, request, *, action, instance_id=None, prepared=None):
    """Check current identity and mint admission without hashing payload bytes."""
    row, record = await _launch_binding(session, actor, published)
    if record is None:
        if prepared is not None:
            raise _changed()
        if request.get("report_digest") is not None or request.get("acknowledge_compatibility_risk") is True:
            raise HTTPException(422, "Ordinary publications have no managed migration report")
        return None
    seal = record.seal
    if (
        prepared is None
        or (prepared.image_id, prepared.manifest_digest, prepared.storage_binding, prepared.report_digest)
        != (row.id, row.manifest_digest, row.storage_binding_json, seal["digest"])
        or request.get("report_digest") not in (None, seal["digest"])
    ):
        raise _changed()
    await _read_rows(session, actor, seal["pins"])
    await run_blocking(recheck_launch_payloads, store, published, prepared.stamps)
    target = LaunchTarget(UUID(row.id), row.manifest_digest, UUID(instance_id) if instance_id is not None else None)
    decision = _decision(seal, prepared.pair, request, action=action, launch_target=target)
    _audit(session, actor, row.id, seal, request, decision, action, instance_id)
    return decision
