# ruff: noqa: F811
"""`oci-chroot` must stay byte-identical while `oci-root` is added beside it.

The expected values in `golden/oci_chroot_origin_dev.json` were recorded by running THIS file against
an unmodified `origin/dev` tree (see `golden/README.md`), not against the code under test. They cover

* the exact cloud-init user data and guest runner bytes for every runner variant, and
* a whole create request through real SQL and the fake provider: the request digest, the stored
  `spec_json`, the Cinder and Nova create arguments and the exact user data handed to Nova.

Nothing here boots a guest.
"""

from __future__ import annotations

import base64
import hashlib
import itertools
import json
import os
import uuid as real_uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_instances
from test_instance_lifecycle import lifecycle_settings, trust_boundary  # noqa: F401
from test_instances import (  # noqa: F401
    DIGEST,
    PROJECT,
    USER,
    cluster_request,
    create_and_advance,
    gpu_request,
    instance_hub,
    request_body,
)

import palimpsest_hub
from palimpsest_hub.instance_models import PalimpsestHubInstance
from palimpsest_hub.services import instance_bootstrap
from palimpsest_hub.services import instance_lifecycle as lifecycle
from palimpsest_hub.services import instances as service

GOLDEN = Path(__file__).parent / "golden" / "oci_chroot_origin_dev.json"
RECORD = os.environ.get("PALIMPSEST_OCI_CHROOT_GOLDEN_RECORD")
# Response keys added after the recording. Each must carry the value that means "unchanged".
ADDED_PROJECTION_KEYS = {"runtime_mode": "oci-chroot"}


def sha256(data: bytes | str) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def settle(name: str, observed: dict) -> None:
    """Compare with the recording, or (only when recording on the reference tree) store it."""
    observed = json.loads(json.dumps(observed, sort_keys=True))
    if RECORD:
        path = Path(RECORD)
        document = json.loads(path.read_text()) if path.exists() else {"cases": {}}
        document["recorded_from_commit"] = os.environ["PALIMPSEST_OCI_CHROOT_GOLDEN_COMMIT"]
        document["recorded_package_version"] = getattr(palimpsest_hub, "__version__", None)
        document["cases"][name] = observed
        path.write_text(json.dumps(document, indent=1, sort_keys=True) + "\n")
        return
    expected = json.loads(GOLDEN.read_text())["cases"][name]
    assert observed == expected, name


# --- Rendered user data, every runner variant -------------------------------------------------

GPU = {
    "image_id": "11111111-1111-4111-8111-111111111111",
    "flavor_id": "gpu.small",
    "pci_alias": "RTX-3060-LHR:1,GA106-audio:1",
    "driver_version": "580.95.05",
    "device_count": 1,
    "project_id": "a" * 32,
    "base_image": {
        "architecture": "x86_64",
        "os_type": "linux",
        "os_hash_algo": "sha512",
        "os_hash_value": "a" * 128,
    },
}
CA = "-----BEGIN CERTIFICATE-----\nMIIBgolden\n-----END CERTIFICATE-----\n"


def guest(**changes) -> dict:
    return {
        "instance_id": "22222222-2222-4222-8222-222222222222",
        "origin": "https://hub.example.test",
        "capability": "golden-bootstrap-capability-0000000000000000",
        "expires_at": 1893553445,
        "layers": [
            {"digest": "sha256:" + "1" * 64, "size_bytes": 4096},
            {"digest": "sha256:" + "2" * 64, "size_bytes": 8192},
        ],
        "mode": "oci-chroot",
        "runtime": {
            "entrypoint": ["/app/server"],
            "cmd": ["--port", "8080"],
            "env": ["PORT=8080", "UNICODE=값"],
            "working_dir": "/app",
            "user": "1000:1000",
        },
        "writable_bytes": 8 * 1024**3,
        "command": ["/app/server", "--port", "8080"],
        "readiness_argv": [],
        "ca_certificates": [],
        **changes,
    }


RENDER_CASES = {
    "plain": guest(),
    "application": guest(mode="application", command=["/bin/echo", "x"]),
    "readiness-restart": guest(
        readiness_argv=["/app/check"],
        restart={"policy": "unless-stopped", "capability": "golden-restart-capability-000000000000000000"},
    ),
    "ca-certificates": guest(ca_certificates=[CA]),
    "gpu": guest(gpu=GPU),
    "cluster": guest(
        command=["/bin/k3s"],
        cluster={
            "profile": "k3s-qualified",
            "role": "server",
            "node_name": "pal-" + "3" * 32,
            "server_instance_id": None,
            "server_address": None,
        },
    ),
    "dev-session": guest(
        readiness_argv=["/app/check"],
        session_report={"capability": "golden-session-capability-000000000000000000", "interval_seconds": 30},
    ),
}


def test_rendered_user_data_and_runners_are_byte_identical_to_origin_dev():
    observed = {
        "runner": {
            "default": sha256(instance_bootstrap.GUEST_RUNNER),
            "gpu": sha256(instance_bootstrap.render_runner(True)),
            "cluster": sha256(instance_bootstrap.render_runner(cluster=True)),
            "session_reporter": sha256(instance_bootstrap.SESSION_REPORTER),
        },
        "user_data": {},
    }
    for name, spec in RENDER_CASES.items():
        rendered = instance_bootstrap.render_bootstrap(json.loads(json.dumps(spec)))
        observed["user_data"][name] = {"sha256": sha256(rendered), "bytes": len(rendered.encode())}
    settle("render", observed)


# --- A whole create request ---------------------------------------------------------------------


@pytest.fixture
def deterministic(monkeypatch):
    """Fixed identifiers and capabilities, so that two source trees can be compared byte for byte."""

    def identities(label):
        counter = itertools.count(1)
        return lambda: real_uuid.UUID(hashlib.md5(f"{label}-{next(counter)}".encode()).hexdigest(), version=4)

    def tokens(label):
        counter = itertools.count(1)
        return lambda size=32: f"golden-{label}-{next(counter):04d}-" + "x" * 24

    monkeypatch.setattr(test_instances, "uuid4", identities("test"))
    monkeypatch.setattr(service, "uuid", SimpleNamespace(uuid4=identities("service"), UUID=real_uuid.UUID))
    monkeypatch.setattr(service, "secrets", SimpleNamespace(token_urlsafe=tokens("bootstrap")))
    monkeypatch.setattr(
        lifecycle, "secrets", SimpleNamespace(token_urlsafe=tokens("session"), token_hex=tokens("lease"))
    )


async def oci_job(h, readiness=True):
    """A completed image job, which is what gives a layer stack `mode == "oci-chroot"`."""
    from sqlalchemy import select

    from palimpsest_hub.image_models import PalimpsestHubImageJob
    from palimpsest_hub.models import PalimpsestHubLayer

    job_id = str(test_instances.uuid4())
    async with h.factory() as session:
        layer = await session.scalar(select(PalimpsestHubLayer).where(PalimpsestHubLayer.blob_digest == DIGEST))
        layer.config_json = {"base_image_digest": None}
        session.add(
            PalimpsestHubImageJob(
                id=job_id,
                project_id=PROJECT,
                created_by=USER,
                request_id=str(test_instances.uuid4()),
                kind="registry",
                name="oci-source",
                request_digest=DIGEST,
                request_json={},
                status="complete",
                output_digests=[DIGEST, DIGEST],
                result_json={
                    "layers": [{"digest": DIGEST, "size_bytes": 66}] * 2,
                    "source": {"root_digest": DIGEST, "manifest_digest": DIGEST, "config_digest": DIGEST},
                    "runtime": {
                        "entrypoint": ["/app/server"],
                        "cmd": ["--port", "8080"],
                        "env": ["PORT=8080"],
                        "working_dir": "/app",
                        "user": "1000:1000",
                    },
                },
            )
        )
        await session.commit()
    return request_body(
        layer_digests=[], image_job_id=job_id, command=[], readiness_argv=["/app/check"] if readiness else []
    )


async def case_application(h, monkeypatch):
    return request_body()


async def case_oci_job_readiness(h, monkeypatch):
    return await oci_job(h)


async def case_oci_job_key_ca_restart_no(h, monkeypatch):
    h.settings.palimpsest_hub_instance_ca_certificates = (CA,)
    body = await oci_job(h)
    return {**body, "key_name": "laptop", "restart": "no", "writable_gib": 2, "boot_gib": 8}


async def case_gpu(h, monkeypatch):
    return await gpu_request(h, monkeypatch)


async def case_cluster_server(h, monkeypatch):
    return await cluster_request(h, monkeypatch)


async def case_dev(h, monkeypatch):
    lifecycle_settings(h)
    return {**await oci_job(h), "lifecycle": "dev", "key_name": "laptop"}


E2E_CASES = {
    "application": case_application,
    "oci-job-readiness": case_oci_job_readiness,
    "oci-job-key-ca-restart-no": case_oci_job_key_ca_restart_no,
    "gpu": case_gpu,
    "cluster-server": case_cluster_server,
    "dev": case_dev,
}


def without_added(projection: dict) -> dict:
    if RECORD:
        return projection
    for key, unchanged in ADDED_PROJECTION_KEYS.items():
        assert projection[key] == unchanged
    return {key: item for key, item in projection.items() if key not in ADDED_PROJECTION_KEYS}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(E2E_CASES))
async def test_create_request_effects_are_identical_to_origin_dev(
    instance_hub, monkeypatch, deterministic, trust_boundary, name
):
    h = instance_hub
    body = await E2E_CASES[name](h, monkeypatch)
    response = await create_and_advance(h, json=body)
    assert response.status_code == 202, response.text
    item = response.json()
    assert len(h.provider.creates) == len(h.provider.volume_creates) == 1
    nova = dict(h.provider.creates[0])
    user_data = base64.b64decode(nova.pop("user_data"))
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, item["id"])
        stored = {"request_digest": row.request_digest, "spec_json": row.spec_json, "status": row.status}
    settle(
        "create/" + name,
        {
            "request": body,
            "stored": stored,
            "cinder_create": h.provider.volume_creates[0],
            "nova_create": nova,
            "user_data": {"sha256": sha256(user_data), "bytes": len(user_data)},
            "projection": without_added(item),
        },
    )


@pytest.mark.skipif(bool(RECORD), reason="replays the recording; meaningless while recording it")
@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(E2E_CASES))
async def test_a_row_stored_by_origin_dev_keeps_its_idempotency_and_reads_as_oci_chroot(instance_hub, name):
    """The row is inserted exactly as `origin/dev` stored it; no key is added or rewritten on read."""
    h = instance_hub
    recorded = json.loads(GOLDEN.read_text())["cases"]["create/" + name]
    body, stored = recorded["request"], recorded["stored"]
    assert "runtime_mode" not in stored["spec_json"]
    now = service.datetime.now(service.UTC)
    async with h.factory() as session:
        session.add(
            PalimpsestHubInstance(
                id=recorded["projection"]["id"],
                project_id=PROJECT,
                created_by=USER,
                request_id=body["request_id"],
                request_digest=stored["request_digest"],
                name=body["name"],
                spec_json=stored["spec_json"],
                status="ready",
                capability_expires_at=now,
                created_at=now,
                updated_at=now,
            )
        )
        await session.commit()
    for replay in (body, {**body, "runtime_mode": "oci-chroot"}):
        response = await h.client.post("/v1/instances", json=replay)
        assert response.status_code == 202, response.text
        assert response.json()["id"] == recorded["projection"]["id"]
        assert (
            response.json()["runtime_mode"] == "oci-chroot" and response.json()["mode"] == stored["spec_json"]["mode"]
        )
    other = await h.client.post("/v1/instances", json={**body, "runtime_mode": "oci-root"})
    assert other.status_code in (409, 422), other.text
    assert h.provider.creates == h.provider.volume_creates == []
    async with h.factory() as session:
        row = await session.get(PalimpsestHubInstance, recorded["projection"]["id"])
        assert row.spec_json == stored["spec_json"] and row.request_digest == stored["request_digest"]
