"""Resolve immutable publication lineage, assess stored lowers, and gate native launch."""

from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from palimpsest_local import layer_composition as policy
from palimpsest_local.base_migration import report_digest
from palimpsest_local.image_manifest import NATIVE_EXECUTION_PLATFORM, manifest_digest
from sqlalchemy import select

from palimpsest_hub.config import get_settings
from palimpsest_hub.image_models import PalimpsestHubPublishedImage
from palimpsest_hub.migration_models import CompositionAudit, CompositionRecord, ImageOrigin
from palimpsest_hub.models import exact_identity
from palimpsest_hub.services import inspection_slots, migration_inspection, published_images
from palimpsest_hub.services.migration_payloads import pin_launch_payloads, recheck_launch_payloads, verify_payloads
from palimpsest_hub.services.worker_leases import run_blocking, sql_mutex

_MAX_PUBLICATIONS = 256


def can_read(actor):
    if not actor or not actor.get("project_id") or not actor.get("user_id"):
        return False
    if actor.get("actor_type") == "image-key":
        return "images:read" in actor.get("image_actions", ()) and "images:composition_read" in actor.get(
            "composition_actions", ()
        )
    return {"packages:inventory", "packages:read", "images:composition_read"} <= set(actor.get("package_actions", ()))


def _refuse(reason, status=422):
    return HTTPException(status, {"reason": reason})


def _layers(image):
    return image["manifest"]["layers"]


def _pins(layers):
    return [(item["digest"], item["size_bytes"]) for item in layers]


def _audience(image, actor):
    visibility = image["visibility"]
    if visibility == "private":
        # Reading private material proves exact ownership; the current token has
        # already proven that owner's membership in the exact target project.
        return policy.Audience(visibility, owner=image["created_by"], project=actor["project_id"])
    return policy.Audience(visibility, project=image["project_id"] if visibility == "internal" else None)


def _base(image, actor):
    manifest = image["manifest"]
    return policy.BaseIdentity(
        image["manifest_digest"],
        manifest["platform"],
        manifest["os_family"],
        manifest["os_version"],
        _audience(image, actor),
    )


def _budget(images):
    settings = get_settings()
    cap = min(settings.palimpsest_hub_max_blob_bytes, settings.palimpsest_hub_migration_max_input_bytes)
    # Separate storage namespaces can require independent reads of the same bytes.
    checked = set()
    total = 0
    for image in images:
        binding = report_digest(image["storage_binding"])
        for item in _layers(image):
            key = (binding, item["digest"], item["size_bytes"])
            if key not in checked:
                checked.add(key)
                total += item["size_bytes"]
    if total > cap:
        raise _refuse("composition-byte-budget-exceeded", 413)
    return cap


async def _inputs(session, actor, base_pin, layer_pins):
    images, origins, records, slots = {}, {}, {}, []

    async def read(pin):
        identity = pin["id"]
        if identity not in images:
            if len(images) >= _MAX_PUBLICATIONS:
                raise _refuse("composition-lineage-budget-exceeded", 413)
            row = await session.get(PalimpsestHubPublishedImage, identity)
            if row is None or not published_images.image_readable(row, actor):
                raise _refuse("composition-input-unavailable", 404)
            if row.manifest_digest != pin["digest"]:
                raise _refuse("composition-input-changed", 409)
            origin = await session.get(ImageOrigin, identity)
            if origin is None or origin.manifest_digest != pin["digest"]:
                raise _refuse("incomplete-chain")
            if origin.kind not in ("ordinary", "legacy", "extension"):
                raise _refuse("managed-publication-input")
            if (origin.kind == "extension") != bool(origin.base_id and origin.base_digest):
                raise _refuse("incomplete-chain")
            # Avoid touching payloads before every source passes auth and graph validation.
            image = await published_images.image_value(session, row, internal=True)
            if image["manifest"]["mode"] != "oci-root":
                raise _refuse("unsupported-image-mode")
            images[identity], origins[identity] = image, origin
        if images[identity]["manifest_digest"] != pin["digest"]:
            raise _refuse("composition-input-changed", 409)
        return images[identity], origins[identity]

    chosen, chosen_origin = await read(base_pin)
    if chosen_origin.kind == "extension":
        raise _refuse("base-must-be-recorded-root")
    if chosen["manifest"]["platform"] != NATIVE_EXECUTION_PLATFORM:
        raise _refuse("composition-platform-not-native")
    output = list(_layers(chosen))
    sizes = {item["digest"]: item["size_bytes"] for item in output}
    chosen_digests = set(sizes)
    for pin in layer_pins:
        selected, origin = await read(pin)
        matching = [i for i, item in enumerate(_layers(selected)) if item["digest"] == pin["layer_digest"]]
        if len(matching) != 1:
            raise _refuse("layer-not-in-store" if not matching else "ambiguous-layer-digest")
        offset = matching[0]
        layer = _layers(selected)[offset]
        output.append(layer)
        if layer["digest"] in chosen_digests:
            raise _refuse("layer-already-in-base")
        slots.append({"publication_id": selected["id"], "ordinal": offset, "layer_id": layer["id"]})
        chain, seen = [(selected, origin)], {selected["id"]}
        while origin.kind == "extension":
            if not origin.base_id or not origin.base_digest:
                raise _refuse("incomplete-chain")
            if origin.base_id in seen:
                raise _refuse("cyclic-chain")
            image, origin = await read({"id": origin.base_id, "digest": origin.base_digest})
            seen.add(image["id"])
            chain.append((image, origin))
        root = chain[-1][0]
        n = len(_layers(root))
        if offset < n:
            raise _refuse("selected-layer-is-recorded-base")
        core_base = _base(root, actor)
        parent_digest = None
        for (lower, _), (upper, _) in zip(reversed(chain[1:]), reversed(chain[:-1]), strict=True):
            lower_layers, upper_layers = _layers(lower), _layers(upper)
            if len(lower_layers) >= len(upper_layers) or _pins(lower_layers) != _pins(
                upper_layers[: len(lower_layers)]
            ):
                raise _refuse("incomplete-chain")
            manifest = upper["manifest"]
            for item in upper_layers[len(lower_layers) : offset + 1]:
                digest = item["digest"]
                if sizes.setdefault(digest, item["size_bytes"]) != item["size_bytes"]:
                    raise _refuse("contradictory-payload-size", 409)
                info = policy.BaseIdentity(
                    core_base.digest,
                    manifest["platform"],
                    manifest["os_family"],
                    manifest["os_version"],
                    core_base.audience,
                )
                record = policy.LayerRecord(
                    digest, manifest["platform"], _audience(upper, actor), parent_digest, info, complete_chain=True
                )
                if records.setdefault(digest, record) != record or (
                    root["id"] == chosen["id"] and digest in chosen_digests
                ):
                    raise _refuse("ambiguous-layer-lineage")
                parent_digest = digest
    if len(output) > 128:
        raise _refuse("composition-layer-limit")
    source_images = list(images.values())
    _budget(source_images)
    spec = {
        "base": asdict(_base(chosen, actor)),
        "ordered": [pin["layer_digest"] for pin in layer_pins],
        "records": {digest: asdict(record) for digest, record in records.items()},
        "audiences": [asdict(_audience(image, actor)) for image in source_images],
        "base_layers": [item["digest"] for item in _layers(chosen)],
    }
    return source_images, spec, output, slots


def _assess(store, images, spec):
    with TemporaryDirectory(prefix="plm-layer-composition-") as temp:
        scratch = Path(temp)
        deadline = monotonic() + 85
        verify_payloads(
            store,
            images,
            scratch=scratch,
            retain=set(spec["base_layers"]) | set(spec["ordered"]),
            deadline=deadline - 40,
        )
        try:
            result = migration_inspection.inspect_composition(scratch, spec, deadline)
        except migration_inspection.InspectionRefused:
            raise _refuse("composition-root-or-payload-invalid") from None
        except migration_inspection.InspectionCapacity:
            raise _refuse("composition-report-budget-exceeded", 503) from None
        if result is None:
            # No worker output (time/CPU/memory exhaustion) supplies no listing evidence.
            result = migration_inspection.composition_report(spec)
        return result


def _input_pins(request):
    return request["base"], request["layers"]


async def check(factory, store, actor, request, *, recheck):
    async with inspection_slots.reserve(factory, actor, "composition-check"):
        await recheck()
        async with factory() as session:
            images, spec, _, _ = await _inputs(session, actor, *_input_pins(request))
        result = await run_blocking(_assess, store, images, spec)
        await recheck()
        async with factory() as session:
            if (await _inputs(session, actor, *_input_pins(request)))[:2] != (images, spec):
                raise _refuse("composition-input-changed", 409)
        return result


def _ack(result, supplied):
    expected = result["acknowledgement_digest"]
    if result["report"]["verdict"] == "refused":
        raise _refuse("composition-refused")
    if expected is not None and supplied is None:
        raise _refuse("composition-acknowledgement-required", 409)
    if expected != supplied:
        raise _refuse("composition-acknowledgement-mismatch", 409)


def _audit(session, actor, image_id, action, operation_id, result, instance_id=None):
    session.add(
        CompositionAudit(
            id=str(uuid4()),
            image_id=image_id,
            actor=actor["user_id"],
            project=actor["project_id"],
            credential_id=actor.get("key_id"),
            action=action,
            operation_id=operation_id,
            instance_id=instance_id,
            report_digest=result["report_digest"],
            acknowledgement_digest=result["acknowledgement_digest"],
        )
    )


def _marker(seal):
    return {"schema": "palimpsest.layer-composition.v1", "seal_digest": report_digest(seal)}


async def _replay(session, actor, request):
    row = await session.scalar(
        select(PalimpsestHubPublishedImage).where(
            exact_identity(PalimpsestHubPublishedImage.project_id, actor["project_id"]),
            PalimpsestHubPublishedImage.request_id == request["request_id"],
        )
    )
    if row is None:
        return None
    if row.created_by != actor["user_id"] or row.name != request["name"]:
        raise _refuse("composition-request-id-conflicts", 409)
    record = await _binding(session, row)
    if record is None:
        raise _refuse("composition-request-id-conflicts", 409)
    seal = record.seal
    if (
        seal["base"] != request["base"]
        or seal["layers"] != request["layers"]
        or seal["assessment"]["report_digest"] != request["report_digest"]
        or seal["assessment"]["acknowledgement_digest"] != request.get("acknowledgement_digest")
    ):
        raise _refuse("composition-request-id-conflicts", 409)
    if not published_images.image_readable(row, actor) or not await _source_authority(session, actor, record):
        raise _refuse("composition-input-unavailable", 404)
    return await published_images.image_value(session, row, actor=actor)


async def create(factory, store, actor, request, *, recheck):
    await recheck()
    async with factory() as session:
        replay = await _replay(session, actor, request)
        if replay is not None:
            return replay
    async with inspection_slots.reserve(factory, actor, "composition-create"):
        return await _create(factory, store, actor, request, recheck=recheck)


async def _create(factory, store, actor, request, *, recheck):
    from palimpsest_hub.api.hub import _locked_blobs

    async with factory() as session:
        resolved = await _inputs(session, actor, *_input_pins(request))
    images, spec, layers, slots = resolved
    result = await run_blocking(_assess, store, images, spec)
    if request["report_digest"] != result["report_digest"]:
        raise _refuse("composition-report-changed", 409)
    _ack(result, request.get("acknowledgement_digest"))
    audience = result["report"]["audience"]
    visibility = audience["visibility"]
    if audience.get("owner") not in (None, actor["user_id"]) or audience.get("project") not in (
        None,
        actor["project_id"],
    ):
        raise _refuse("composition-audience-unavailable", 403)
    seal = {
        "base": request["base"],
        "layers": request["layers"],
        "slots": slots,
        "inputs": [{"id": image["id"], "digest": image["manifest_digest"]} for image in images],
        "assessment": result,
    }
    base = images[0]["manifest"]
    output = published_images.normalized(
        {
            **{
                key: base[key]
                for key in ("schema", "mode", "platform", "os_family", "os_version", "base_image_digest", "runtime")
            },
            "source": {"kind": "local", "metadata": {"composition": _marker(seal)}},
            "layers": [{key: item[key] for key in ("digest", "size_bytes")} for item in layers],
        }
    )
    destination_proof = await run_blocking(
        published_images.prepare_composition_destination, store, actor, output, visibility
    )
    await recheck()
    digests = {item["digest"] for image in images for item in _layers(image)}
    async with _locked_blobs(store, list(digests)), sql_mutex(factory, published_images.IMAGE_MUTEX) as session:
        replay = await _replay(session, actor, request)
        if replay is not None:
            return replay
        if await _inputs(session, actor, *_input_pins(request)) != resolved:
            raise _refuse("composition-input-changed", 409)
        row = await published_images.register_image(
            session,
            store,
            actor,
            request["request_id"],
            request["name"],
            output,
            visibility=visibility,
            source_base=(request["base"]["id"], request["base"]["digest"]),
            composition_destination=destination_proof,
        )
        session.add(CompositionRecord(image_id=row.id, manifest_digest=row.manifest_digest, seal=seal))
        await session.flush()
        _audit(session, actor, row.id, "create", request["request_id"], result)
        await recheck()
        await session.refresh(row)
        response = await published_images.image_value(session, row, actor=actor)
        await session.commit()
        return response


async def _binding(session, row):
    metadata = row.manifest_json.get("source", {}).get("metadata")
    marker = metadata.get("composition") if isinstance(metadata, dict) else None
    marked = isinstance(metadata, dict) and "composition" in metadata
    origin = await session.get(ImageOrigin, row.id)
    record = await session.get(CompositionRecord, row.id)
    if not marked and record is None and (origin is None or origin.kind != "composition"):
        return None
    try:
        valid = (
            record is not None
            and origin is not None
            and origin.kind == "composition"
            and origin.manifest_digest == record.manifest_digest == row.manifest_digest
            and marker == _marker(record.seal)
            and {"id": origin.base_id, "digest": origin.base_digest} == record.seal["base"]
            and record.seal["assessment"]["report"]["verdict"] in ("clean", "acknowledgement-required")
            and record.seal["assessment"]["report"]["audience"]["visibility"] == row.visibility
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        valid = False
    if not valid:
        raise _refuse("composition-provenance-changed", 409)
    return record


async def _source_authority(session, actor, record):
    if not can_read(actor):
        return False
    for pin in record.seal["inputs"]:
        source = await session.get(PalimpsestHubPublishedImage, pin["id"])
        if source is None or not published_images.image_readable(source, actor):
            return False
        if source.manifest_digest != pin["digest"] or source.manifest_digest != manifest_digest(source.manifest_json):
            raise _refuse("composition-input-changed", 409)
    return True


async def summary(session, row, actor):
    record = await _binding(session, row)
    if record is None or not await _source_authority(session, actor, record):
        return None
    result = record.seal["assessment"]
    return {
        "report_digest": result["report_digest"],
        "acknowledgement_digest": result["acknowledgement_digest"],
        "verdict": result["report"]["verdict"],
        "ordered_digests": result["report"]["ordered_digests"],
        "base": record.seal["base"],
        "layers": record.seal["layers"],
    }


async def _launch_binding(session, actor, published):
    row = await session.get(PalimpsestHubPublishedImage, published["id"])
    if row is None or not published_images.image_readable(row, actor):
        raise _refuse("composition-input-unavailable", 404)
    record = await _binding(session, row)
    if record is not None:
        if not await _source_authority(session, actor, record):
            raise _refuse("composition-input-unavailable", 404)
        if (row.manifest_digest, row.manifest_json, row.storage_binding_json) != (
            published["manifest_digest"],
            published["manifest"],
            published["storage_binding"],
        ) or published.get("composition") is None:
            raise _refuse("composition-provenance-changed", 409)
    return record


async def prepare_launch(factory, store, actor, published):
    async with factory() as session:
        record = await _launch_binding(session, actor, published)
        if record is None:
            return None
        seal = record.seal
        images, _, layers, slots = await _inputs(session, actor, seal["base"], seal["layers"])
        if (
            slots != seal["slots"]
            or [{"id": image["id"], "digest": image["manifest_digest"]} for image in images] != seal["inputs"]
            or _pins(layers) != _pins(_layers(published))
        ):
            raise _refuse("composition-provenance-changed", 409)
        marker = _marker(record.seal)
    cap = _budget([published])
    stamps = await run_blocking(pin_launch_payloads, store, published, deadline=monotonic() + 15 + cap / (32 << 20))
    return (published["id"], published["manifest_digest"], published["storage_binding"], marker), stamps


async def admit_launch(session, store, actor, published, request, *, action, instance_id, prepared):
    record = await _launch_binding(session, actor, published)
    supplied = request.get("composition_acknowledgement_digest")
    if record is None:
        if supplied is not None:
            raise _refuse("publication-has-no-composition-report")
        return
    if prepared is None or prepared[0] != (
        published["id"],
        published["manifest_digest"],
        published["storage_binding"],
        _marker(record.seal),
    ):
        raise _refuse("composition-provenance-changed", 409)
    result = record.seal["assessment"]
    _ack(result, supplied)
    await run_blocking(recheck_launch_payloads, store, published, prepared[1])
    _audit(session, actor, published["id"], action, request["request_id"], result, instance_id)
