# ruff: noqa: F811
"""`runtime_mode="oci-root"` admission: real SQL and instance API, fake cloud.

These tests define what the Hub refuses and what it hands to a carrier. They do not boot a carrier,
run its PID 1 or qualify SSH: no test here is evidence that an oci-root guest works.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi import HTTPException
from palimpsest_local import hub_instance_gpu as guest_gpu
from palimpsest_local import hub_instance_root as guest_init
from palimpsest_local.image_manifest import manifest_digest, manifest_from_result
from pydantic import ValidationError
from sqlalchemy import func, select
from test_instances import (  # noqa: F401
    DIGEST,
    PAYLOAD,
    PROJECT,
    USER,
    advance_instance,
    create_and_advance,
    gpu_request,
    guest_spec,
    instance_hub,
    request_body,
)

from palimpsest_hub.api import instances
from palimpsest_hub.image_models import PalimpsestHubImageJob, PalimpsestHubPublicationPayload
from palimpsest_hub.instance_models import PalimpsestHubInstance
from palimpsest_hub.models import PalimpsestHubLayer
from palimpsest_hub.services import instance_oci_root as oci_root
from palimpsest_hub.services import instance_options, published_images
from palimpsest_hub.services.blob_references import retain_blob

CARRIER_HASH = "c" * 128
# `register_image` accepts only bytes with the SquashFS magic; nothing mounts them here.
OCI_PAYLOAD = b"hsqs-oci-root-admission-fixture"
OCI_DIGEST = "sha256:" + hashlib.sha256(OCI_PAYLOAD).hexdigest()
RUNTIME = {
    "entrypoint": ["/app/server"],
    "cmd": ["--port", "8080"],
    "env": ["PORT=8080"],
    "working_dir": "/app",
    "user": "1000:1000",
}


def carrier_record(**changes):
    return {
        "architecture": "x86_64",
        "os_type": "linux",
        "os_hash_algo": "sha512",
        "os_hash_value": CARRIER_HASH,
        "contract": oci_root.CARRIER_CONTRACT,
        **changes,
    }


def configure_carrier(h, monkeypatch, image_id, content=CARRIER_HASH, **features):
    h.settings.palimpsest_hub_instance_oci_root_carriers = {image_id: carrier_record(**features)}
    image = h.provider.get_image
    monkeypatch.setattr(
        h.provider,
        "get_image",
        lambda identity: {
            **image(identity),
            "properties": {},
            "size": 64 * 1024**2,
            "os_hash_algo": "sha512",
            "os_hash_value": content,
        },
    )


async def proven_job(
    h, monkeypatch, *, proof=True, converted=True, receipt_digest=OCI_DIGEST, stop_signal=None, name="oci-root-source"
):
    """A completed, published image job as the build worker records it (conversion receipts).

    The shape is the one `hub_image_builder.materialized_result` writes, taken from a job that a real
    worker built on 2026-12-23: `metadata.image` holds descriptors only and names no policy; each layer
    carries the converter's receipt for exactly its bytes. `proof=False` is a producer that declares
    another reserved-path policy.
    """
    monkeypatch.setattr(published_images, "get_settings", lambda: SimpleNamespace())
    descriptor = {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": DIGEST, "size": 1045}
    receipt = {"ordinal": 0, "image_digest": receipt_digest, "image_size": len(OCI_PAYLOAD), "filesystem": "squashfs"}
    manifest = manifest_from_result(
        {
            "layers": [
                {
                    "digest": OCI_DIGEST,
                    "size_bytes": len(OCI_PAYLOAD),
                    **(
                        {
                            "source": {
                                "conversion": {"cache_result": "cold_miss", "receipt": receipt},
                                "oci_layer": {"ordinal": 0},
                            }
                        }
                        if converted
                        else {}
                    ),
                }
            ],
            "runtime": RUNTIME,
            "source": {
                "metadata": {
                    **({"stop_signal": stop_signal} if stop_signal is not None else {}),
                    "image": {
                        "config_descriptor": descriptor,
                        "layers": [{"ordinal": 0}],
                        "manifest_descriptor": descriptor,
                        "platform": {"architecture": "amd64", "os": "linux"},
                        "root_descriptor": descriptor,
                        **({} if proof else {"reserved_path_policy": "other.policy"}),
                    },
                }
            },
        },
        os_family="alpine",
        os_version="3",
        source_kind="registry",
    )
    job_id, job_request = str(uuid4()), str(uuid4())
    source = h.store.root / "oci-root-worker-output"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_bytes(OCI_PAYLOAD)
    h.store.publish_verified(source, h.store.inspect_file(source, max_bytes=len(OCI_PAYLOAD)))
    async with h.factory() as session:
        await session.merge(  # A second import of the same layers finds the payload staged already.
            PalimpsestHubPublicationPayload(
                project_id=PROJECT, created_by=USER, blob_digest=OCI_DIGEST, size_bytes=len(OCI_PAYLOAD)
            )
        )
        await session.commit()
        await published_images.register_image(
            session,
            h.store,
            {"project_id": PROJECT, "user_id": USER},
            job_request,
            name,
            manifest,
            image_id=job_id,
            require_staged=True,
        )
        session.add(
            PalimpsestHubImageJob(
                id=job_id,
                project_id=PROJECT,
                created_by=USER,
                request_id=job_request,
                name=name,
                kind="registry",
                request_digest=OCI_DIGEST,
                request_json={},
                status="complete",
                output_digests=[OCI_DIGEST],
                result_json={"layers": manifest["layers"], "source": {}, "runtime": RUNTIME, "manifest": manifest},
            )
        )
        await session.commit()
    return job_id


async def oci_root_body(h, monkeypatch, **overrides):
    job_id = await proven_job(h, monkeypatch)
    body = request_body(layer_digests=[], image_job_id=job_id, command=[], runtime_mode="oci-root", **overrides)
    configure_carrier(h, monkeypatch, body["image_id"])
    return body


async def nothing_happened(h):
    """No instance row and no provider write: the refusal came before any allocation."""
    async with h.factory() as session:
        assert await session.scalar(select(func.count()).select_from(PalimpsestHubInstance)) == 0
    assert h.provider.volume_creates == h.provider.creates == []


def detail(response):
    return json.dumps(response.json()["detail"])


@pytest.mark.asyncio
async def test_oci_root_without_a_configured_carrier_is_refused_before_quota_reads_or_allocation(
    instance_hub, monkeypatch
):
    h = instance_hub
    job_id = await proven_job(h, monkeypatch)

    def no_quota_read():
        raise AssertionError("refusal must precede the access preflight")

    monkeypatch.setattr(h.provider, "get_limits", no_quota_read)
    for configured in ("absent", "empty"):
        if configured == "empty":
            h.settings.palimpsest_hub_instance_oci_root_carriers = {}
        body = request_body(layer_digests=[], image_job_id=job_id, command=[], runtime_mode="oci-root")
        response = await h.client.post("/v1/instances", json=body)
        assert response.status_code == 422, response.text
        assert "no operator-qualified carrier image is configured" in detail(response)
        assert "oci-chroot was not substituted" in detail(response) and len(detail(response)) < 400
    await nothing_happened(h)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        # This carrier ships no driver and no profile is configured; the GPU rules are tested below.
        ({"gpu_profile": "rtx-qualified"}, "GPU profile is not operator-qualified"),
        ({"cluster_profile": "k3s-qualified"}, "excludes cluster profiles"),
        ({"lifecycle": "dev"}, "lifecycle=service only"),
        ({"volumes": {"data": {"create": True}}}, "excludes managed volumes"),
    ],
)
async def test_oci_root_with_gpu_cluster_dev_or_volumes_is_422_even_when_a_carrier_exists(
    instance_hub, monkeypatch, change, reason
):
    h = instance_hub
    body = await oci_root_body(h, monkeypatch)
    response = await h.client.post("/v1/instances", json={**body, **change})
    assert response.status_code == 422, response.text
    assert reason in response.text
    await nothing_happened(h)
    # The same selectors stay available to the default mode: the request model did not narrow it.
    without = {key: item for key, item in {**body, **change}.items() if key not in ("runtime_mode", "volumes")}
    assert instances.InstanceRequest.model_validate(without).runtime_mode == "oci-chroot"


def test_service_refuses_the_same_combinations_for_callers_that_bypass_the_request_model():
    settings = SimpleNamespace(palimpsest_hub_instance_oci_root_carriers={"carrier": carrier_record()})
    base = {"runtime_mode": "oci-root", "image_id": "carrier"}
    for change in ({"gpu_profile": "g"}, {"cluster_profile": "c"}, {"cluster_server_id": "s"}, {"lifecycle": "dev"}):
        with pytest.raises(Exception) as refusal:
            oci_root.admit_request({**base, **change}, settings)
        assert refusal.value.status_code == 422
    oci_root.admit_request(base, settings)
    with pytest.raises(Exception) as unknown:
        oci_root.selected({"runtime_mode": "oci-root-v2"})
    assert unknown.value.status_code == 409


@pytest.mark.asyncio
async def test_oci_root_requires_the_carrier_as_image_and_oci_chroot_refuses_a_carrier(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_body(h, monkeypatch)
    other = await h.client.post("/v1/instances", json={**body, "image_id": str(uuid4())})
    assert other.status_code == 422 and "operator-qualified carrier image" in other.text
    chroot = {key: item for key, item in body.items() if key != "runtime_mode"}
    as_base = await h.client.post("/v1/instances", json=chroot)
    assert as_base.status_code == 422 and "boots only with runtime_mode=oci-root" in as_base.text
    await nothing_happened(h)


@pytest.mark.asyncio
async def test_oci_root_refuses_application_layers(instance_hub, monkeypatch):
    h = instance_hub
    application = request_body(runtime_mode="oci-root")
    configure_carrier(h, monkeypatch, application["image_id"])
    response = await h.client.post("/v1/instances", json=application)
    assert response.status_code == 422 and "not application layers" in response.text
    await nothing_happened(h)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["other-policy", "unconverted-layer", "receipt-of-other-bytes", "job-without-manifest"]
)
async def test_oci_root_refuses_an_image_not_proven_free_of_the_reserved_directory(instance_hub, monkeypatch, case):
    h = instance_hub
    if case == "job-without-manifest":
        job_id = str(uuid4())
        async with h.factory() as session:
            layer = await session.scalar(select(PalimpsestHubLayer).where(PalimpsestHubLayer.blob_digest == DIGEST))
            layer.config_json = {"base_image_digest": None}
            session.add(
                PalimpsestHubImageJob(
                    id=job_id,
                    project_id=PROJECT,
                    created_by=USER,
                    request_id=str(uuid4()),
                    kind="registry",
                    name="older-job",
                    request_digest=DIGEST,
                    request_json={},
                    status="complete",
                    output_digests=[DIGEST],
                    result_json={"layers": [], "source": {}, "runtime": RUNTIME},
                )
            )
            await session.commit()
    else:
        job_id = await proven_job(
            h,
            monkeypatch,
            proof=case != "other-policy",
            converted=case != "unconverted-layer",
            receipt_digest=DIGEST if case == "receipt-of-other-bytes" else OCI_DIGEST,
        )
    body = request_body(layer_digests=[], image_job_id=job_id, command=[], runtime_mode="oci-root")
    configure_carrier(h, monkeypatch, body["image_id"])
    response = await h.client.post("/v1/instances", json=body)
    assert response.status_code == 422, response.text
    assert "/.palimpsest" in response.text and "rebuild the image" in response.text
    await nothing_happened(h)
    # The default mode still accepts the very same image.
    default = {key: item for key, item in body.items() if key != "runtime_mode"}
    h.settings.palimpsest_hub_instance_oci_root_carriers = {}
    assert (await create_and_advance(h, json=default)).status_code == 202


@pytest.mark.asyncio
async def test_oci_root_boot_volume_must_hold_layers_writable_capacity_and_carrier(instance_hub, monkeypatch):
    h = instance_hub
    # 24 GiB of writable space and the guest's margin do not fit in what ext4 leaves of 25 GiB.
    body = await oci_root_body(h, monkeypatch, boot_gib=25, writable_gib=24)
    response = await h.client.post("/v1/instances", json=body)
    assert response.status_code == 422 and "too small for the oci-root layers" in response.text
    assert "boot_gib must be at least 26 " in response.text
    await nothing_happened(h)
    # What fits is not refused for a flat 1 GiB that a small volume does not lose.
    fitting = {**body, "request_id": str(uuid4()), "boot_gib": 4, "writable_gib": 3}
    assert (await h.client.post("/v1/instances", json=fitting)).status_code == 202


# Free 4 KiB blocks of the state file system after PID 1 grew it, by boot volume size in GiB.
# Measured on 2026-12-23 with e2fsprogs of Ubuntu 24.04: `mke2fs` with the carrier builder's exact
# arguments for the shipped 64 MiB file system, then `resize2fs` to the volume minus the 161 MiB in
# front of the state partition, then `dumpe2fs -h`. The 4 GiB value agrees with what the guest
# printed in local TCG (`state ... bytes=3991379968`, df: 3877672 KiB available with 3776 KiB used).
MEASURED_FREE_BLOCKS = {
    2: 466598,
    3: 720534,
    4: 974452,
    6: 1482324,
    8: 1990187,
    12: 3005922,
    16: 4021657,
    18: 4529529,
    19: 4783465,
    20: 5037401,
    24: 6053145,
    32: 8084624,
    48: 12147591,
    64: 16210567,
}
EXT4_WITHHELD = 16 * 1024**2  # `f_bavail` is `f_bfree` minus ext4's reserved clusters.
PID1_FILES = 8 * 1024**2  # Host key, journal use and directories PID 1 made before the check.


def guest_accepts(boot_gib, layer_bytes, writable_gib):
    """The guest's own first-boot check against the measured free space of that volume size."""
    available = MEASURED_FREE_BLOCKS[boot_gib] * 4096 - EXT4_WITHHELD - PID1_FILES
    spec = {"layers": [{"size_bytes": size} for size in layer_bytes], "writable_bytes": writable_gib * 1024**3}
    return available >= guest_init.capacity_needed(spec)


def hub_admits(boot_gib, layer_bytes, writable_gib):
    spec = {
        "layers": [{"size_bytes": size} for size in layer_bytes],
        "writable_gib": writable_gib,
        "boot_gib": boot_gib,
    }
    try:
        oci_root.require_capacity(spec)
    except HTTPException as error:
        assert error.status_code == 422 and f"at least {oci_root.minimum_boot_gib(spec)} " in error.detail
        assert oci_root.minimum_boot_gib(spec) > boot_gib
        return False
    assert oci_root.minimum_boot_gib(spec) <= boot_gib
    return True


def test_hub_admission_never_allocates_a_volume_that_the_guest_then_refuses():
    """Review N4: 1 GiB of headroom ignored ext4's own share, about 3 % of the volume."""
    assert oci_root.GUEST_CAPACITY_MARGIN == guest_init.CAPACITY_MARGIN
    # The reviewer's example: a 1 GiB layer and the largest writable size that the old rule allowed.
    assert guest_accepts(18, [1024**3], 16) and not guest_accepts(19, [1024**3], 17)
    assert not hub_admits(19, [1024**3], 17)
    admitted = refused_with_room = 0
    for boot_gib in MEASURED_FREE_BLOCKS:
        for layers in ([4096], [300 * 1024**2], [1024**3], [3 * 1024**3, 700 * 1024**2, 4096], [7 * 1024**3]):
            largest_hub = largest_guest = 0
            for writable_gib in range(1, boot_gib):
                hub, in_guest = (
                    hub_admits(boot_gib, layers, writable_gib),
                    guest_accepts(boot_gib, layers, writable_gib),
                )
                # The one direction that must never happen: admitted, allocated, refused by the guest.
                assert in_guest or not hub, (boot_gib, layers, writable_gib)
                largest_hub = writable_gib if hub else largest_hub
                largest_guest = writable_gib if in_guest else largest_guest
                admitted += hub
            # And the estimate is not wasteful: at most 1 GiB of writable size below what really fits.
            assert largest_guest - largest_hub <= 1, (boot_gib, layers, largest_hub, largest_guest)
            refused_with_room += largest_guest > largest_hub
    assert admitted > 500 and refused_with_room > 0
    # The estimate itself: 4 % of the volume and 256 MiB, monotonic, and never above what was measured.
    for boot_gib, blocks in MEASURED_FREE_BLOCKS.items():
        measured = blocks * 4096 - EXT4_WITHHELD - PID1_FILES
        assert oci_root.guest_capacity(boot_gib) <= measured
        assert measured - oci_root.guest_capacity(boot_gib) < boot_gib * 1024**3 // 80 + 128 * 1024**2
    capacities = [oci_root.guest_capacity(size) for size in range(1, 4097)]
    assert capacities == sorted(capacities) and oci_root.guest_capacity(100) == 96 * 1024**3 - 256 * 1024**2


@pytest.mark.asyncio
async def test_oci_root_create_stores_the_selector_and_sends_one_json_document_without_runner_code(
    instance_hub, monkeypatch
):
    h = instance_hub
    body = await oci_root_body(h, monkeypatch, readiness_argv=["/app/check"], key_name="laptop")
    response = await create_and_advance(h, json=body)
    assert response.status_code == 202, response.text
    item = response.json()
    # `mode` keeps its provenance meaning; the new selector is a separate field.
    assert (item["runtime_mode"], item["mode"], item["status"]) == ("oci-root", "oci-chroot", "booting")
    assert item["writable_storage"] == oci_root.WRITABLE_STORAGE
    assert item["restart"]["policy"] == "unless-stopped"
    assert h.provider.volume_creates[0]["image_id"] == body["image_id"]
    nova = h.provider.creates[0]
    assert nova["key_name"] == "laptop"
    raw = base64.b64decode(nova["user_data"]).decode()
    assert not raw.startswith("#cloud-config") and "write_files" not in raw and "runner.py" not in raw
    assert "import " not in raw and len(raw) < 4096
    document = json.loads(raw)
    assert set(document) == {"schema", "contract", "reserved_root", "spec"}
    assert document["schema"] == oci_root.BOOTSTRAP_SCHEMA and document["contract"] == oci_root.CARRIER_CONTRACT
    assert document["reserved_root"] == "/.palimpsest"
    guest = document["spec"]
    assert guest["runtime_mode"] == "oci-root" and guest["mode"] == "oci-chroot"
    assert guest["instance_id"] == item["id"] and guest["origin"] == "https://hub.example.test"
    assert guest["layers"] == [{"digest": OCI_DIGEST, "size_bytes": len(OCI_PAYLOAD)}]
    assert guest["command"] == ["/app/server", "--port", "8080"] and guest["runtime"] == RUNTIME
    assert guest["readiness_argv"] == ["/app/check"] and guest["writable_bytes"] == 1024**3
    assert guest["restart"]["policy"] == "unless-stopped" and "session_report" not in guest
    assert "gpu" not in guest and "cluster" not in guest
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, item["id"])
        assert row.spec_json["runtime_mode"] == "oci-root"
        assert row.spec_json["oci_root"] == {
            "contract": oci_root.CARRIER_CONTRACT,
            "reserved_root": "/.palimpsest",
            "carrier": {
                "image_id": body["image_id"],
                "architecture": "x86_64",
                "os_type": "linux",
                "os_hash_algo": "sha512",
                "os_hash_value": CARRIER_HASH,
            },
        }
        assert row.capability_hash == hashlib.sha256(guest["capability"].encode()).hexdigest()
        assert guest["capability"] not in json.dumps(row.spec_json)
    # The existing guest capability contract serves the carrier unchanged.
    auth = {"Authorization": "Bearer " + guest["capability"]}
    layer = await h.client.get(f"/v1/instance-bootstrap/{item['id']}/layers/{OCI_DIGEST}", headers=auth)
    assert layer.status_code == 200 and layer.content == OCI_PAYLOAD
    ready = {"instance_id": item["id"], "status": "ready", "exit_code": None, "stdout": "", "stderr": ""}
    assert (
        await h.client.put(f"/v1/instance-bootstrap/{item['id']}/result", json=ready, headers=auth)
    ).status_code == 204
    shown = (await h.client.get("/v1/instances/" + item["id"])).json()
    assert (shown["status"], shown["runtime_mode"]) == ("ready", "oci-root")
    # Idempotent replay; and the selector is part of the immutable request.
    assert (await create_and_advance(h, json=body)).json()["id"] == item["id"]
    default = {key: value for key, value in body.items() if key != "runtime_mode"}
    assert (await h.client.post("/v1/instances", json=default)).status_code == 409
    assert len(h.provider.creates) == len(h.provider.volume_creates) == 1
    assert (await h.client.delete("/v1/instances/" + item["id"])).status_code == 202
    assert h.provider.deletes == [item["server_id"]]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("features", "declared", "expected"),
    [
        ({}, 3, None),  # Strict old disk: never send the new optional key.
        ({"supports_stop_signal": "true"}, None, None),  # Historical job, even with a new disk.
        ({"supports_stop_signal": "true"}, 2, 2),
        ({"supports_stop_signal": "true"}, 28, 28),
        ({"supports_stop_signal": "true"}, True, None),
    ],
)
async def test_declared_stop_signal_is_sent_only_to_a_capable_carrier(
    instance_hub, monkeypatch, features, declared, expected
):
    h = instance_hub
    job_id = await proven_job(h, monkeypatch, stop_signal=declared)
    body = request_body(layer_digests=[], image_job_id=job_id, command=[], runtime_mode="oci-root")
    configure_carrier(h, monkeypatch, body["image_id"], **features)
    response = await create_and_advance(h, json=body)
    assert response.status_code == 202, response.text
    document = json.loads(base64.b64decode(h.provider.creates[0]["user_data"]))
    spec = guest_init.validate_bootstrap(document, now=h.clock.now.timestamp())
    assert spec["runtime"] == RUNTIME
    if expected is None:
        assert "stop_signal" not in spec
    else:
        assert guest_init.retained_spec(spec)["stop_signal"] == spec["stop_signal"] == expected


@pytest.mark.asyncio
async def test_one_image_imported_before_and_after_the_worker_records_its_signal_needs_the_job_id(
    instance_hub, monkeypatch
):
    h = instance_hub
    before = await proven_job(h, monkeypatch)
    after = await proven_job(h, monkeypatch, stop_signal=3, name="oci-root-again")
    async with h.factory() as session:
        manifests = []
        for job in (before, after):
            manifests.append((await session.get(PalimpsestHubImageJob, job)).result_json["manifest"])
            await retain_blob(session, OCI_DIGEST, "image-job", job)  # As the job's completion records it.
        await session.commit()
    assert manifests[0]["layers"] == manifests[1]["layers"]
    assert manifest_digest(manifests[0]) != manifest_digest(manifests[1])
    body = request_body(layer_digests=[OCI_DIGEST], command=[], runtime_mode="oci-root")
    configure_carrier(h, monkeypatch, body["image_id"], supports_stop_signal="true")
    refused = await h.client.post("/v1/instances", json=body)
    assert refused.status_code == 422 and "Select image_job_id" in refused.text
    await nothing_happened(h)
    chosen = await create_and_advance(h, json={**body, "image_job_id": after})
    assert chosen.status_code == 202, chosen.text
    assert json.loads(base64.b64decode(h.provider.creates[0]["user_data"]))["spec"]["stop_signal"] == 3


@pytest.mark.asyncio
async def test_oci_root_carrier_with_other_glance_content_is_refused_before_allocation(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_body(h, monkeypatch)
    configure_carrier(h, monkeypatch, body["image_id"], content="d" * 128)
    response = await h.client.post("/v1/instances", json=body)
    assert response.status_code == 422 and "Qualified base image content changed" in response.text
    await nothing_happened(h)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["removed", "repinned"])
async def test_oci_root_carrier_requalification_between_volume_and_server_sends_no_nova_create(
    instance_hub, monkeypatch, change
):
    h = instance_hub
    body = await oci_root_body(h, monkeypatch)
    accepted = await h.client.post("/v1/instances", json=body)
    assert accepted.status_code == 202 and accepted.json()["provider_phase"] == "volume_ready", accepted.text
    if change == "removed":
        h.settings.palimpsest_hub_instance_oci_root_carriers = {}
    else:
        h.settings.palimpsest_hub_instance_oci_root_carriers = {
            body["image_id"]: carrier_record(os_hash_value="e" * 128)
        }
    advanced = await advance_instance(h, accepted.json())
    assert advanced.status_code == 422, advanced.text
    assert h.provider.creates == [] and len(h.provider.volume_creates) == 1
    shown = (await h.client.get("/v1/instances/" + accepted.json()["id"])).json()
    assert (shown["status"], shown["error_code"]) == ("error", "create_inputs_changed")
    assert shown["server_create_attempted"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("marked", [True, False])
async def test_changing_only_the_stop_signal_marker_ends_a_prepared_create(instance_hub, monkeypatch, marked):
    """docs/install.md tells the operator to drain these before the marker is added or removed."""
    h = instance_hub
    marker = {"supports_stop_signal": "true"}
    body = await oci_root_body(h, monkeypatch)
    before, after = (marker, {}) if marked else ({}, marker)
    h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: carrier_record(**before)}
    accepted = await h.client.post("/v1/instances", json=body)
    assert accepted.status_code == 202 and accepted.json()["provider_phase"] == "volume_ready", accepted.text
    h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: carrier_record(**after)}
    advanced = await advance_instance(h, accepted.json())
    assert advanced.status_code == 422, advanced.text
    assert h.provider.creates == [] and len(h.provider.volume_creates) == 1
    shown = (await h.client.get("/v1/instances/" + accepted.json()["id"])).json()
    assert (shown["status"], shown["error_code"]) == ("error", "create_inputs_changed")


@pytest.mark.asyncio
async def test_oci_root_reuses_only_an_instance_that_was_itself_admitted_as_oci_root(instance_hub, monkeypatch):
    h = instance_hub
    job_id = await proven_job(h, monkeypatch, stop_signal=3)
    body = request_body(layer_digests=[], image_job_id=job_id, command=[], runtime_mode="oci-root")
    configure_carrier(h, monkeypatch, body["image_id"], supports_stop_signal="true")
    first = (await create_and_advance(h, json=body)).json()
    reuse = request_body(
        image_id=body["image_id"], layer_digests=[], source_instance_id=first["id"], command=[], runtime_mode="oci-root"
    )
    reused = await create_and_advance(h, json=reuse)
    assert reused.status_code == 202, reused.text
    assert reused.json()["runtime_mode"] == "oci-root" and len(h.provider.creates) == 2
    for creation in h.provider.creates:
        document = json.loads(base64.b64decode(creation["user_data"]))
        assert document["spec"]["stop_signal"] == 3
    # A default-mode instance of the same image carries no proof and cannot be promoted.
    h.settings.palimpsest_hub_instance_oci_root_carriers[str(uuid4())] = carrier_record()
    chroot = request_body(layer_digests=[], image_job_id=body["image_job_id"], command=[])
    plain = (await create_and_advance(h, json=chroot)).json()
    assert plain["runtime_mode"] == "oci-chroot"
    promote = request_body(
        image_id=body["image_id"], layer_digests=[], source_instance_id=plain["id"], command=[], runtime_mode="oci-root"
    )
    refused = await h.client.post("/v1/instances", json=promote)
    assert refused.status_code == 422 and "admitted as oci-root" in refused.text
    assert len(h.provider.creates) == 3


def test_carrier_configuration_is_validated_and_kept_apart_from_base_images():
    from palimpsest_hub.config import Settings

    identity = str(uuid4())
    assert oci_root.validate_carriers({identity: carrier_record()}) == {identity: carrier_record()}
    for broken in (
        {"not-a-uuid": carrier_record()},
        {identity.upper(): carrier_record()},
        {identity: carrier_record(architecture="aarch64")},
        {identity: carrier_record(supports_stop_signal="false")},
        {identity: carrier_record(supports_stop_signal=True)},
        {identity: carrier_record(os_hash_value="C" * 128)},
        {identity: carrier_record(os_hash_algo="md5")},
        {identity: carrier_record(contract="palimpsest.instance.oci-root.carrier.v0")},
        {identity: {key: item for key, item in carrier_record().items() if key != "contract"}},
        {identity: {**carrier_record(), "secret": "x"}},
        {str(uuid4()): carrier_record() for _ in range(oci_root.MAX_CARRIERS + 1)},
    ):
        with pytest.raises(ValueError):
            oci_root.validate_carriers(broken)
    values = {
        "database_url": "sqlite+aiosqlite:///fixture.db",
        "redis_url": "redis://localhost:6379",
        "palimpsest_hub_local_path": "/var/empty/cas",
        "os_auth_url": "https://keystone.example/v3",
        "os_username": "service",
        "os_password": "fixture",
        "os_project_name": "service",
    }
    assert Settings(**values).palimpsest_hub_instance_oci_root_carriers == {}
    assert Settings(**values, palimpsest_hub_instance_oci_root_carriers={identity: carrier_record()})
    with pytest.raises(ValidationError, match="contract is invalid"):
        Settings(**values, palimpsest_hub_instance_oci_root_carriers={identity: carrier_record(contract="v2")})
    base = {key: item for key, item in carrier_record().items() if key != "contract"}
    with pytest.raises(ValidationError, match="cannot also be a base"):
        Settings(
            **values,
            palimpsest_hub_instance_oci_root_carriers={identity: carrier_record()},
            palimpsest_hub_instance_base_images={identity: base},
        )


def test_instance_options_list_carriers_apart_from_base_images():
    from test_instance_options import Provider, actor, image, settings

    provider = Provider()
    provider.image_rows = [
        image("usable"),
        image("carrier", os_hash_algo="sha512", os_hash_value=CARRIER_HASH),
        image("carrier-other-bytes", os_hash_algo="sha512", os_hash_value="0" * 128),
    ]
    plain = instance_options.choices(provider, actor(), settings())
    assert {item["id"] for item in plain["images"]} == {"usable", "carrier", "carrier-other-bytes"}
    assert plain["runtime_modes"] == {"oci-chroot": {"default": True}, "oci-root": {"carrier_images": []}}
    configured = settings()
    configured.palimpsest_hub_instance_oci_root_carriers = {
        "carrier": carrier_record(),
        "carrier-other-bytes": carrier_record(),
    }
    offered = instance_options.choices(provider, actor(), configured)
    assert [item["id"] for item in offered["images"]] == ["usable"]
    assert [item["id"] for item in offered["runtime_modes"]["oci-root"]["carrier_images"]] == ["carrier"]


class CapturedConnection:
    """Stands in for the guest's HTTPS connection and keeps what PID 1 would send."""

    sent: list = []

    def __init__(self, timeout):
        pass

    def request(self, method, path, body=None, headers=None):
        self.sent.append((method, path, body, headers))

    def getresponse(self):
        return SimpleNamespace(status=204, read=lambda size: b"")

    def close(self):
        pass


@pytest.mark.asyncio
async def test_hub_user_data_and_guest_reports_satisfy_the_carrier_pid_1_contract(instance_hub, monkeypatch, tmp_path):
    """Both sides of the contract in one process: what the Hub renders is what the guest module accepts,
    and what the guest module sends is what the Hub accepts. No carrier and no network are involved."""
    from palimpsest_local import hub_instance_root as guest
    from palimpsest_local import nova_ceph_boot as precedent

    assert (guest.BOOTSTRAP_SCHEMA, guest.CARRIER_CONTRACT, guest.RESERVED_ROOT) == (
        oci_root.BOOTSTRAP_SCHEMA,
        oci_root.CARRIER_CONTRACT,
        oci_root.RESERVED_ROOT,
    )
    h = instance_hub
    h.settings.palimpsest_hub_instance_ca_certificates = (
        "-----BEGIN CERTIFICATE-----\nMIIBfixture\n-----END CERTIFICATE-----\n",
    )
    body = await oci_root_body(h, monkeypatch, readiness_argv=["/app/check"], key_name="laptop")
    item = (await create_and_advance(h, json=body)).json()
    raw = base64.b64decode(h.provider.creates[0]["user_data"])
    now = h.clock.now.timestamp()
    spec = guest.validate_bootstrap(precedent.strict_json(raw), now=now)
    assert spec["instance_id"] == item["id"] and len(spec["ca_certificates"]) == 1
    # The marker PID 1 compares with the user data is the one the Hub puts into Nova server metadata.
    assert h.provider.creates[0]["metadata"]["palimpsest_instance_id"] == spec["instance_id"]
    retained = guest.retained_spec(spec)
    assert guest.validate_spec(retained, retained=True) and spec["capability"] not in json.dumps(retained)
    CapturedConnection.sent = []
    clock = SimpleNamespace(time=lambda: now, sleep=lambda seconds: None)
    client = guest.HubClient(spec, connect=CapturedConnection, clock=clock)
    result_file = tmp_path / "result.json"

    def read_guest_owned_result(path, *, private, maximum):
        # The real reader requires UID 0; this API contract runs unprivileged on the host.
        assert path == str(result_file) and private
        data = result_file.read_bytes()
        assert len(data) <= maximum
        return data

    monkeypatch.setattr(precedent, "read_regular", read_guest_owned_result)
    client.ledger = guest.ResultLedger(str(result_file))
    assert client.report("ready", stdout="listening " + spec["capability"]) is True
    assert client.ledger.load()["state"] == "acknowledged"
    client.report_restart(1, -9, "backoff")
    (_, result_path, result_body, result_headers), (_, restart_path, restart_body, restart_headers) = (
        CapturedConnection.sent
    )
    accepted = await h.client.put(result_path, content=result_body, headers=result_headers)
    assert accepted.status_code == 204, accepted.text
    shown = (await h.client.get("/v1/instances/" + item["id"])).json()
    assert shown["status"] == "ready" and shown["result"]["stdout"] == "listening [redacted bootstrap capability]"
    restarted = await h.client.put(restart_path, content=restart_body, headers=restart_headers)
    assert restarted.status_code == 204, restarted.text
    restart = (await h.client.get("/v1/instances/" + item["id"])).json()["restart"]
    assert (restart["restarts"], restart["last_exit_code"], restart["state"]) == (1, -9, "backoff")
    # A setup failure uses the Hub's closed error vocabulary; the precise code stays on the console.
    failed = guest.HubClient(spec, connect=CapturedConnection, clock=clock).result_body(
        "error", "guest_execution_failed", None, "", "oci-root init failed at layers: layer_digest_mismatch"
    )
    assert instances.InstanceResult.model_validate_json(failed).error_code == "guest_execution_failed"


async def expire(h, instance_id, **changes):
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, instance_id)
        row.capability_expires_at = h.clock.now - timedelta(seconds=1)
        for name, value in changes.items():
            setattr(row, name, value)
        await session.commit()


async def stored(h, instance_id):
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, instance_id)
        return row.status, row.result_json, row.result_recorded_at, row.updated_at, row.error_code


@pytest.mark.asyncio
async def test_an_identical_replay_of_the_stored_oci_root_result_is_acknowledged_after_the_expiry(
    instance_hub, monkeypatch
):
    """Review N6: the Hub stored `ready`, the 204 was lost and the next attempt came after the expiry."""
    h = instance_hub
    body = await oci_root_body(h, monkeypatch, readiness_argv=["/app/check"])
    item = (await create_and_advance(h, json=body)).json()
    guest = json.loads(base64.b64decode(h.provider.creates[0]["user_data"]).decode())["spec"]
    path = f"/v1/instance-bootstrap/{item['id']}/result"
    auth = {"Authorization": "Bearer " + guest["capability"]}
    ready = {"instance_id": item["id"], "status": "ready", "exit_code": None, "stdout": "up", "stderr": ""}
    sent = json.dumps(ready, separators=(",", ":")).encode()
    headers = {**auth, "Content-Type": "application/json"}
    # Nothing is stored yet: after the expiry a first result is as unwelcome as before.
    await expire(h, item["id"])
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 404
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, item["id"])
        row.capability_expires_at = h.clock.now + timedelta(seconds=600)
        await session.commit()
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 204  # Stored; reply "lost".
    before = await stored(h, item["id"])
    assert before[0] == "ready" and before[1]["stdout"] == "up"
    await expire(h, item["id"])
    h.clock.now += timedelta(seconds=30)
    # The guest sends the very same bytes again: acknowledged, and nothing about the row changes.
    replayed = await h.client.put(path, content=sent, headers=headers)
    assert replayed.status_code == 204 and replayed.headers["cache-control"] == "no-store"
    assert await stored(h, item["id"]) == before
    assert (await h.client.get("/v1/instances/" + item["id"])).json()["status"] == "ready"
    # A different result, in any field, is still not found and changes nothing.
    for change in (
        {"stdout": "up!"},
        {"stderr": "x"},
        {"status": "error", "error_code": "guest_execution_failed"},
        {"exit_code": 0},
    ):
        other = await h.client.put(path, json={**ready, **change}, headers=auth)
        assert other.status_code == 404, change
    reread = await stored(h, item["id"])  # The owner's GET above reconciled the row: only `updated_at` moved.
    assert reread[:3] + reread[4:] == before[:3] + before[4:]
    # The capability checks are not weakened: another token, no token, another instance's id.
    wrong = {"Authorization": "Bearer " + "w" * 43, "Content-Type": "application/json"}
    assert (await h.client.put(path, content=sent, headers=wrong)).status_code == 404
    assert (await h.client.put(path, content=sent, headers={"Content-Type": "application/json"})).status_code in (
        401,
        403,
        404,
    )
    elsewhere = f"/v1/instance-bootstrap/{uuid4()}/result"
    assert (await h.client.put(elsewhere, content=sent, headers=headers)).status_code in (404, 409)
    # The other guest routes stay closed after the expiry.
    layer = await h.client.get(f"/v1/instance-bootstrap/{item['id']}/layers/{OCI_DIGEST}", headers=auth)
    assert layer.status_code == 404
    # A deleted row or a row without its capability answers nothing, replay or not.
    await expire(h, item["id"], status="deleting")
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 404
    await expire(h, item["id"], status="ready", capability_hash=None)
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 404
    assert (await stored(h, item["id"]))[1] == before[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["stopped", "stopping"])
async def test_an_identical_oci_root_replay_after_the_expiry_is_acknowledged_for_a_stopped_row_too(
    instance_hub, monkeypatch, status
):
    """Review R4: the 409 for stopped rows came before the replay was looked at."""
    h = instance_hub
    body = await oci_root_body(h, monkeypatch, readiness_argv=["/app/check"])
    item = (await create_and_advance(h, json=body)).json()
    guest = json.loads(base64.b64decode(h.provider.creates[0]["user_data"]).decode())["spec"]
    path = f"/v1/instance-bootstrap/{item['id']}/result"
    auth = {"Authorization": "Bearer " + guest["capability"]}
    ready = {"instance_id": item["id"], "status": "ready", "exit_code": None, "stdout": "up", "stderr": ""}
    sent = json.dumps(ready, separators=(",", ":")).encode()
    headers = {**auth, "Content-Type": "application/json"}
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 204  # Stored; reply "lost".
    # Stopped before the capability expired: nothing changes, a stopped row accepts no result.
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, item["id"])
        row.status = status
        await session.commit()
    before = await stored(h, item["id"])
    assert before[0] == status and before[1]["stdout"] == "up"
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 409
    await expire(h, item["id"])
    before = await stored(h, item["id"])
    # After the expiry the very same bytes are acknowledged, and the row is exactly as it was.
    replayed = await h.client.put(path, content=sent, headers=headers)
    assert replayed.status_code == 204 and replayed.headers["cache-control"] == "no-store"
    assert await stored(h, item["id"]) == before
    # Anything else is refused as for a running row, and still changes nothing.
    for change in ({"stdout": "up!"}, {"status": "error", "error_code": "guest_execution_failed"}):
        assert (await h.client.put(path, json={**ready, **change}, headers=auth)).status_code == 404, change
    wrong = {"Authorization": "Bearer " + "w" * 43, "Content-Type": "application/json"}
    assert (await h.client.put(path, content=sent, headers=wrong)).status_code == 404
    assert await stored(h, item["id"]) == before
    await expire(h, item["id"], status="deleted")
    assert (await h.client.put(path, content=sent, headers=headers)).status_code == 404


@pytest.mark.asyncio
async def test_a_stopped_oci_chroot_row_answers_the_result_endpoint_as_before(instance_hub, monkeypatch):
    """R4 is for `oci-root` only: 409 while the capability is valid, 404 after it expired."""
    h = instance_hub
    body = await oci_root_body(h, monkeypatch, readiness_argv=["/app/check"])
    default = {key: item for key, item in body.items() if key != "runtime_mode"}
    h.settings.palimpsest_hub_instance_oci_root_carriers = {}
    item = (await create_and_advance(h, json=default)).json()
    assert item["runtime_mode"] == "oci-chroot"
    guest = guest_spec(h.provider)
    path = f"/v1/instance-bootstrap/{item['id']}/result"
    auth = {"Authorization": "Bearer " + guest["capability"]}
    ready = {"instance_id": item["id"], "status": "ready", "exit_code": None, "stdout": "up", "stderr": ""}
    assert (await h.client.put(path, json=ready, headers=auth)).status_code == 204
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, item["id"])
        row.status = "stopped"
        await session.commit()
    before = await stored(h, item["id"])
    assert (await h.client.put(path, json=ready, headers=auth)).status_code == 409
    await expire(h, item["id"])
    before = await stored(h, item["id"])
    assert (await h.client.put(path, json=ready, headers=auth)).status_code == 404
    assert await stored(h, item["id"]) == before


@pytest.mark.asyncio
async def test_an_expired_oci_chroot_capability_still_refuses_an_identical_replay(instance_hub, monkeypatch):
    """The default mode's result endpoint is unchanged by N6."""
    h = instance_hub
    body = await oci_root_body(h, monkeypatch, readiness_argv=["/app/check"])
    default = {key: item for key, item in body.items() if key != "runtime_mode"}
    h.settings.palimpsest_hub_instance_oci_root_carriers = {}
    item = (await create_and_advance(h, json=default)).json()
    assert item["runtime_mode"] == "oci-chroot"
    guest = guest_spec(h.provider)
    path = f"/v1/instance-bootstrap/{item['id']}/result"
    auth = {"Authorization": "Bearer " + guest["capability"]}
    ready = {"instance_id": item["id"], "status": "ready", "exit_code": None, "stdout": "up", "stderr": ""}
    assert (await h.client.put(path, json=ready, headers=auth)).status_code == 204
    assert (await h.client.put(path, json=ready, headers=auth)).status_code == 204  # Unexpired: as before.
    await expire(h, item["id"])
    assert (await h.client.put(path, json=ready, headers=auth)).status_code == 404


# --- GPU: only through a profile that is bound to a GPU carrier ----------------------------------

DRIVER = "535.309.01"
GPU_DISK_BYTES = 342884352  # 225 MiB of CPU carrier layout and a 102 MiB driver partition.
GPU_ALIAS = "GTX-1080-Ti:1"
GPU_PROFILE = "gtx-oci-root"


def gpu_carrier_record(**changes):
    return carrier_record(**{"gpu_driver_version": DRIVER, "disk_bytes": str(GPU_DISK_BYTES), **changes})


async def oci_root_gpu_body(h, monkeypatch, *, stop_signal=None, **overrides):
    """An `oci-root` request with a GPU profile bound to a GPU carrier. SQL and provider fixtures only:
    nothing here loads a driver, and no test in this file is evidence that a GPU computes."""
    job_id = await proven_job(h, monkeypatch, stop_signal=stop_signal)
    body = request_body(
        layer_digests=[],
        image_job_id=job_id,
        command=[],
        runtime_mode="oci-root",
        gpu_profile=GPU_PROFILE,
        flavor_id="gpu-gtx1080ti",
        **overrides,
    )
    configure_carrier(h, monkeypatch, body["image_id"])
    h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: gpu_carrier_record()}
    h.settings.palimpsest_hub_instance_gpu_profiles[GPU_PROFILE] = {
        "image_id": body["image_id"],
        "flavor_id": body["flavor_id"],
        "pci_alias": GPU_ALIAS,
        "driver_version": DRIVER,
        "device_count": 1,
        "project_ids": [PROJECT],
    }
    monkeypatch.setattr(
        h.provider,
        "fetch_flavor_extra_specs",
        lambda flavor: {**flavor, "extra_specs": {"pci_passthrough:alias": GPU_ALIAS}},
    )
    return body


def no_quota_read(h, monkeypatch):
    def refuse():
        raise AssertionError("the refusal must precede the access preflight")

    monkeypatch.setattr(h.provider, "get_limits", refuse)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_signal", [None, 3])
async def test_oci_root_gpu_binds_the_profile_to_its_gpu_carrier_and_sends_driver_and_count_only(
    instance_hub, monkeypatch, stop_signal
):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch, key_name="laptop", stop_signal=stop_signal)
    features = {"supports_stop_signal": "true"} if stop_signal is not None else {}
    h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: gpu_carrier_record(**features)}
    response = await create_and_advance(h, json=body)
    assert response.status_code == 202, response.text
    item = response.json()
    assert (item["runtime_mode"], item["gpu_profile"], item["status"]) == ("oci-root", GPU_PROFILE, "booting")
    pin = {key: carrier_record()[key] for key in ("architecture", "os_type", "os_hash_algo", "os_hash_value")}
    # The stored qualification has the keys of an oci-chroot GPU row; its guest image is the carrier.
    assert item["gpu"] == {
        "image_id": body["image_id"],
        "flavor_id": "gpu-gtx1080ti",
        "pci_alias": GPU_ALIAS,
        "driver_version": DRIVER,
        "device_count": 1,
        "project_id": PROJECT,
        "base_image": pin,
    }
    assert item["restart"]["policy"] == "no"
    assert h.provider.volume_creates[0]["image_id"] == body["image_id"]
    assert h.provider.creates[0]["flavor_id"] == "gpu-gtx1080ti"
    raw = base64.b64decode(h.provider.creates[0]["user_data"]).decode()
    assert not raw.startswith("#cloud-config") and "runner.py" not in raw and "import " not in raw
    document = json.loads(raw)
    assert set(document) == {"schema", "contract", "reserved_root", "spec"}
    # The guest verifies the driver and the exact count; the flavor, the alias and the project stay here.
    assert document["spec"]["gpu"] == {"driver_version": DRIVER, "device_count": 1}
    assert GPU_ALIAS not in raw and PROJECT not in raw and "gpu-gtx1080ti" not in raw
    # The GPU carrier's PID 1 accepts exactly this document; the CPU carrier's refuses the key.
    now = h.clock.now.timestamp()
    with pytest.raises(guest_init.BootError) as refused:
        guest_init.validate_bootstrap(json.loads(raw), now=now)
    assert refused.value.code == "spec_fields"
    guest_gpu.install()
    try:
        spec = guest_init.validate_bootstrap(json.loads(raw), now=now)
        retained = guest_init.retained_spec(spec)
        assert retained["gpu"] == {"driver_version": DRIVER, "device_count": 1}
        assert retained.get("stop_signal") == stop_signal
    finally:
        guest_gpu.uninstall()
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, item["id"])
        assert row.spec_json["oci_root"]["carrier"] == {
            "image_id": body["image_id"],
            **pin,
            "gpu_driver_version": DRIVER,
            "disk_bytes": str(GPU_DISK_BYTES),
            **features,
        }
        assert row.spec_json["gpu"] == item["gpu"]
    # Idempotent replay: the same request is the same instance and allocates nothing more.
    assert (await create_and_advance(h, json=body)).json()["id"] == item["id"]
    assert len(h.provider.creates) == len(h.provider.volume_creates) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "status", "reason"),
    [
        ("cpu-carrier", 422, "ships no GPU driver"),
        ("unknown-profile", 422, "GPU profile is not operator-qualified"),
        ("invalid-profile", 422, "GPU profile qualification is invalid"),
        ("other-project", 403, "not qualified for the exact caller project"),
        ("other-carrier", 422, "exact oci-root GPU carrier image and flavor"),
        ("base-image-profile", 422, "exact oci-root GPU carrier image and flavor"),
        ("other-flavor", 422, "exact oci-root GPU carrier image and flavor"),
        ("other-driver", 422, "differs from the driver its oci-root GPU carrier ships"),
        ("more-devices-than-aliases", 422, "exceeds the devices its PCI aliases pass through"),
        ("restart", 422, "excludes GPU"),
    ],
)
async def test_oci_root_gpu_mismatch_is_refused_before_quota_reads_or_allocation(
    instance_hub, monkeypatch, case, status, reason
):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch)
    profile = h.settings.palimpsest_hub_instance_gpu_profiles[GPU_PROFILE]
    if case == "cpu-carrier":
        h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: carrier_record()}
    elif case == "unknown-profile":
        h.settings.palimpsest_hub_instance_gpu_profiles.clear()
    elif case == "invalid-profile":
        profile["pci_alias"] = "/dev/nvidia0"
    elif case == "other-project":
        profile["project_ids"] = ["f" * 32]
    elif case == "other-carrier":
        other = str(uuid4())
        h.settings.palimpsest_hub_instance_oci_root_carriers[other] = gpu_carrier_record()
        profile["image_id"] = other
    elif case == "base-image-profile":
        # A profile that was qualified for the default mode: its image is an Ubuntu base image.
        base = str(uuid4())
        h.settings.palimpsest_hub_instance_base_images[base] = {
            key: item for key, item in carrier_record().items() if key != "contract"
        }
        profile["image_id"] = base
    elif case == "other-flavor":
        profile["flavor_id"] = "gpu-rtx3060"
    elif case == "other-driver":
        profile["driver_version"] = "580.95.05"
    elif case == "more-devices-than-aliases":
        profile["device_count"] = 2
    elif case == "restart":
        body = {**body, "restart": "unless-stopped", "readiness_argv": ["/app/check"]}
    no_quota_read(h, monkeypatch)
    response = await h.client.post("/v1/instances", json=body)
    assert response.status_code == status, response.text
    assert reason in response.text
    await nothing_happened(h)


@pytest.mark.asyncio
async def test_a_carrier_bound_gpu_profile_never_selects_the_default_mode(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch)
    no_quota_read(h, monkeypatch)
    default = {key: item for key, item in body.items() if key != "runtime_mode"}
    on_carrier = await h.client.post("/v1/instances", json=default)
    assert on_carrier.status_code == 422 and "boots only with runtime_mode=oci-root" in on_carrier.text
    # With an Ubuntu base image instead: the profile was not qualified for that guest.
    on_base = await h.client.post("/v1/instances", json={**default, "image_id": str(uuid4())})
    assert on_base.status_code == 422 and "needs runtime_mode=oci-root" in on_base.text
    await nothing_happened(h)


@pytest.mark.asyncio
async def test_oci_root_gpu_flavor_and_profile_must_agree_before_any_volume_exists(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch)
    # A GPU flavor on the GPU carrier without a profile: refused like on any other image.
    plain = {key: item for key, item in body.items() if key != "gpu_profile"}
    without = await h.client.post("/v1/instances", json=plain)
    assert without.status_code == 422 and "require an explicit operator-qualified GPU profile" in without.text
    # The flavor passes through other devices than the profile was qualified with.
    monkeypatch.setattr(
        h.provider,
        "fetch_flavor_extra_specs",
        lambda flavor: {**flavor, "extra_specs": {"pci_passthrough:alias": "RTX-3060-LHR:1"}},
    )
    other = await h.client.post("/v1/instances", json={**body, "request_id": str(uuid4())})
    assert other.status_code == 422 and "exact qualified PCI aliases" in other.text
    # Glance holds other bytes than the carrier that was qualified.
    configure_carrier(h, monkeypatch, body["image_id"], content="d" * 128)
    h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: gpu_carrier_record()}
    changed = await h.client.post("/v1/instances", json={**body, "request_id": str(uuid4())})
    assert changed.status_code == 422 and "Qualified base image content changed" in changed.text
    await nothing_happened(h)


@pytest.mark.asyncio
async def test_a_raw_gpu_carrier_image_must_have_the_disk_size_its_record_declares(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch)
    image = h.provider.get_image

    def uploaded(size, disk_format="raw"):
        monkeypatch.setattr(
            h.provider, "get_image", lambda identity: {**image(identity), "disk_format": disk_format, "size": size}
        )

    # The record says 342884352 bytes; Glance holds a raw image of another size.
    uploaded(GPU_DISK_BYTES + 1024**2)
    other = await h.client.post("/v1/instances", json=body)
    assert other.status_code == 422 and "differs from its qualified disk_bytes" in other.text
    await nothing_happened(h)
    # A converted image has no such size to compare; the content pin is what binds it.
    uploaded(200 * 1024**2, "qcow2")
    assert (await h.client.post("/v1/instances", json={**body, "request_id": str(uuid4())})).status_code == 202
    # The builder's disk as it is.
    uploaded(GPU_DISK_BYTES)
    assert (await h.client.post("/v1/instances", json={**body, "request_id": str(uuid4())})).status_code == 202
    # A CPU carrier declares no size and is not judged.
    assert oci_root.require_carrier_size({"oci_root": {"carrier": carrier_record()}}, "raw", 1) is None
    assert oci_root.require_carrier_size({}, "raw", 1) is None


@pytest.mark.asyncio
async def test_a_gpu_carrier_without_a_gpu_request_boots_like_any_carrier(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch)
    monkeypatch.setattr(h.provider, "fetch_flavor_extra_specs", lambda flavor: {**flavor, "extra_specs": {}})
    plain = {key: item for key, item in body.items() if key != "gpu_profile"}
    response = await create_and_advance(h, json=plain)
    assert response.status_code == 202, response.text
    assert response.json()["gpu"] is None and response.json()["gpu_profile"] is None
    assert "gpu" not in json.loads(base64.b64decode(h.provider.creates[0]["user_data"]).decode())["spec"]


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["driver", "disk-bytes", "profile-removed", "profile-device-count", "cpu-carrier"])
async def test_oci_root_gpu_requalification_between_volume_and_server_sends_no_nova_create(
    instance_hub, monkeypatch, change
):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch)
    accepted = await h.client.post("/v1/instances", json=body)
    assert accepted.status_code == 202 and accepted.json()["provider_phase"] == "volume_ready", accepted.text
    profile = h.settings.palimpsest_hub_instance_gpu_profiles[GPU_PROFILE]
    if change == "driver":
        # The operator replaced the carrier's driver and requalified the profile for it.
        h.settings.palimpsest_hub_instance_oci_root_carriers = {
            body["image_id"]: gpu_carrier_record(gpu_driver_version="535.999.99")
        }
        profile["driver_version"] = "535.999.99"
    elif change == "disk-bytes":
        h.settings.palimpsest_hub_instance_oci_root_carriers = {
            body["image_id"]: gpu_carrier_record(disk_bytes=str(GPU_DISK_BYTES + 1024**2))
        }
    elif change == "profile-removed":
        h.settings.palimpsest_hub_instance_gpu_profiles.clear()
    elif change == "profile-device-count":
        profile["pci_alias"], profile["device_count"] = "GTX-1080-Ti:2", 2
    else:
        h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: carrier_record()}
    advanced = await advance_instance(h, accepted.json())
    assert advanced.status_code == 422, advanced.text
    assert h.provider.creates == [] and len(h.provider.volume_creates) == 1
    shown = (await h.client.get("/v1/instances/" + accepted.json()["id"])).json()
    assert (shown["status"], shown["error_code"]) == ("error", "create_inputs_changed")
    assert shown["server_create_attempted"] is False


def test_the_driver_partition_of_a_gpu_carrier_is_taken_off_the_capacity_the_hub_counts_on():
    cpu, gpu = carrier_record(), gpu_carrier_record()
    reserved = GPU_DISK_BYTES - 225 * 1024**2
    assert oci_root.CARRIER_BASELINE_BYTES == 225 * 1024**2 and reserved == 102 * 1024**2
    assert oci_root.reserved_bytes(cpu) == oci_root.reserved_bytes(None) == oci_root.reserved_bytes({}) == 0
    assert oci_root.reserved_bytes(gpu) == reserved
    # 11 GiB of writable space fit in 12 GiB with 20 MiB to spare on the CPU carrier, not on the GPU carrier.
    spec = {"layers": [{"size_bytes": 4096}], "writable_gib": 11, "boot_gib": 12}
    oci_root.require_capacity(spec)
    oci_root.require_capacity({**spec, "oci_root": {"carrier": {"image_id": "c", **cpu}}})
    bound = {**spec, "oci_root": {"carrier": {"image_id": "c", **gpu}}}
    with pytest.raises(HTTPException) as refusal:
        oci_root.require_capacity(bound)
    assert refusal.value.status_code == 422 and "boot_gib must be at least 13 " in refusal.value.detail
    assert oci_root.minimum_boot_gib(spec) == 12 and oci_root.minimum_boot_gib(bound) == 13
    oci_root.require_capacity({**bound, "boot_gib": 13})
    for boot_gib, blocks in MEASURED_FREE_BLOCKS.items():
        assert oci_root.guest_capacity(boot_gib, reserved) == oci_root.guest_capacity(boot_gib) - reserved
        # The state file system of the GPU layout is `reserved` bytes shorter than the measured one. It
        # then has at most that much less free space (its own metadata shrinks too), so the estimate
        # stays below what the guest finds. The GPU layout itself was not measured here.
        measured_cpu_layout = blocks * 4096 - EXT4_WITHHELD - PID1_FILES
        assert oci_root.guest_capacity(boot_gib, reserved) <= measured_cpu_layout - reserved
    # The one observation of the GPU layout itself: in local TCG its PID 1 grew a 4 GiB volume to a state
    # file system of 3888627712 bytes, where the CPU layout gives 3991379968: 98 MiB less for 102 MiB.
    assert 0 < 3991379968 - 3888627712 <= reserved
    assert oci_root.guest_capacity(4, reserved) <= 3888627712 - EXT4_WITHHELD - PID1_FILES
    # Every size: the minimum is the smallest volume that the rule admits.
    for layers in ([4096], [3 * 1024**3, 900 * 1024**2], [20 * 1024**3]):
        for writable_gib in (1, 8, 31, 64):
            wanted = {
                "layers": [{"size_bytes": size} for size in layers],
                "writable_gib": writable_gib,
                "oci_root": {"carrier": {"image_id": "c", **gpu}},
            }
            least = oci_root.minimum_boot_gib(wanted)
            needed = oci_root.capacity_needed(wanted)
            assert oci_root.guest_capacity(least, reserved) >= needed > oci_root.guest_capacity(least - 1, reserved)
            assert least >= oci_root.minimum_boot_gib({key: wanted[key] for key in ("layers", "writable_gib")})


@pytest.mark.asyncio
async def test_oci_root_gpu_boot_volume_must_also_hold_the_driver_partition(instance_hub, monkeypatch):
    h = instance_hub
    body = await oci_root_gpu_body(h, monkeypatch, boot_gib=12, writable_gib=11)
    response = await h.client.post("/v1/instances", json=body)
    assert response.status_code == 422 and "boot_gib must be at least 13 " in response.text
    await nothing_happened(h)
    # The same sizes on a CPU carrier, without a GPU, fit.
    h.settings.palimpsest_hub_instance_oci_root_carriers = {body["image_id"]: carrier_record()}
    monkeypatch.setattr(h.provider, "fetch_flavor_extra_specs", lambda flavor: {**flavor, "extra_specs": {}})
    cpu = {key: item for key, item in body.items() if key != "gpu_profile"}
    assert (await h.client.post("/v1/instances", json={**cpu, "request_id": str(uuid4())})).status_code == 202


def test_gpu_carrier_configuration_names_its_driver_and_disk_size_or_neither():
    from palimpsest_hub.config import Settings

    identity = str(uuid4())
    assert oci_root.validate_carriers({identity: gpu_carrier_record()}) == {identity: gpu_carrier_record()}
    assert oci_root.gpu_driver(gpu_carrier_record()) == DRIVER and oci_root.gpu_driver(carrier_record()) is None
    for broken in (
        carrier_record(gpu_driver_version=DRIVER),
        carrier_record(disk_bytes=str(GPU_DISK_BYTES)),
        gpu_carrier_record(gpu_driver_version="535"),
        gpu_carrier_record(gpu_driver_version="latest"),
        gpu_carrier_record(gpu_driver_version="535.309.01-open"),
        gpu_carrier_record(disk_bytes="0"),
        gpu_carrier_record(disk_bytes="-1"),
        gpu_carrier_record(disk_bytes="342884352 "),
        gpu_carrier_record(disk_bytes="0x1470000"),
        gpu_carrier_record(disk_bytes=str(225 * 1024**2)),  # No driver partition: not a GPU carrier's disk.
        gpu_carrier_record(disk_bytes=str(GPU_DISK_BYTES + 1)),
        gpu_carrier_record(disk_bytes=str(65 * 1024**3)),
        {**gpu_carrier_record(), "disk_bytes": GPU_DISK_BYTES},
        {**gpu_carrier_record(), "gpu": "yes"},
    ):
        with pytest.raises(ValueError):
            oci_root.validate_carriers({identity: broken})
    values = {
        "database_url": "sqlite+aiosqlite:///fixture.db",
        "redis_url": "redis://localhost:6379",
        "palimpsest_hub_local_path": "/var/empty/cas",
        "os_auth_url": "https://keystone.example/v3",
        "os_username": "service",
        "os_password": "fixture",
        "os_project_name": "service",
    }
    profile = {
        "image_id": identity,
        "flavor_id": "gpu-gtx1080ti",
        "pci_alias": GPU_ALIAS,
        "driver_version": DRIVER,
        "device_count": 1,
        "project_ids": [PROJECT],
    }
    bound = Settings(
        **values,
        palimpsest_hub_instance_oci_root_carriers={identity: gpu_carrier_record()},
        palimpsest_hub_instance_gpu_profiles={GPU_PROFILE: profile},
    )
    assert bound.palimpsest_hub_instance_gpu_profiles[GPU_PROFILE].image_id == identity
    for carriers, changed, message in (
        ({identity: carrier_record()}, {}, "ships no GPU driver"),
        ({identity: gpu_carrier_record()}, {"driver_version": "580.95.05"}, "differs from the driver"),
        ({identity: gpu_carrier_record()}, {"device_count": 2}, "exceeds the devices"),
        ({}, {}, "content-pinned instance base image"),
    ):
        with pytest.raises(ValidationError, match=message):
            Settings(
                **values,
                palimpsest_hub_instance_oci_root_carriers=carriers,
                palimpsest_hub_instance_gpu_profiles={GPU_PROFILE: {**profile, **changed}},
            )
    # A GPU carrier is no more a base image than a CPU carrier.
    base = {key: item for key, item in carrier_record().items() if key != "contract"}
    with pytest.raises(ValidationError, match="cannot also be a base"):
        Settings(
            **values,
            palimpsest_hub_instance_oci_root_carriers={identity: gpu_carrier_record()},
            palimpsest_hub_instance_base_images={identity: base},
            palimpsest_hub_instance_gpu_profiles={GPU_PROFILE: profile},
        )
    # A profile of the default mode next to a carrier-bound one: both are accepted as they are.
    chroot_image = str(uuid4())
    both = Settings(
        **values,
        palimpsest_hub_instance_oci_root_carriers={identity: gpu_carrier_record()},
        palimpsest_hub_instance_base_images={chroot_image: base},
        palimpsest_hub_instance_gpu_profiles={
            GPU_PROFILE: profile,
            "rtx-chroot": {**profile, "image_id": chroot_image, "driver_version": "580.95.05"},
        },
    )
    assert set(both.palimpsest_hub_instance_gpu_profiles) == {GPU_PROFILE, "rtx-chroot"}


def test_instance_options_list_a_gpu_carrier_among_the_carriers():
    from test_instance_options import Provider, actor, image, settings

    provider = Provider()
    provider.image_rows = [image("usable"), image("gpu-carrier", os_hash_algo="sha512", os_hash_value=CARRIER_HASH)]
    configured = settings()
    configured.palimpsest_hub_instance_oci_root_carriers = {"gpu-carrier": gpu_carrier_record()}
    offered = instance_options.choices(provider, actor(), configured)
    assert [item["id"] for item in offered["images"]] == ["usable"]
    assert [item["id"] for item in offered["runtime_modes"]["oci-root"]["carrier_images"]] == ["gpu-carrier"]
