"""Canonical wire and process-boundary tests for the OCI hard worker."""

from __future__ import annotations

import base64
import errno
import hashlib
import io
import json
import os
import signal
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

import palimpsest_local.oci_materializer as materializer
import palimpsest_local.oci_materializer_worker as worker
import palimpsest_local.oci_store as oci_store
import palimpsest_local.vz_worker as vz_worker
from palimpsest_local.errors import ArtifactValidationError
from palimpsest_local.oci_converter import DEFAULT_LAYER_CONVERSION_LIMITS, LAYER_INTAKE_POLICY_ID
from palimpsest_local.oci_image import OCIImageRef
from palimpsest_local.oci_materializer import OCIHardWorkerError
from palimpsest_local.oci_packer import (
    DEFAULT_SQUASHFS_PACK_POLICY,
    SERVICE_IMAGE_SQUASHFS_PACK_POLICY,
    SQUASHFS_PACK_POLICY_ID,
    SQUASHFS_STRUCTURAL_VERIFIER_ID,
    LeasedSquashFS,
    PackedSquashFSReceipt,
    SquashFSPackError,
    SquashFSPackPolicy,
    SquashFSPackProfile,
    SquashFSToolchainIdentity,
    VerifiedSquashFSToolchain,
)
from palimpsest_local.oci_provenance import (
    OCI_IMAGE_CONFIG_MEDIA_TYPE,
    OCI_IMAGE_INDEX_MEDIA_TYPE,
    OCI_IMAGE_MANIFEST_MEDIA_TYPE,
    OCI_LAYER_MEDIA_TYPE,
    Descriptor,
    Platform,
    ProvenanceSource,
)
from palimpsest_local.oci_source import LocalLayoutSource, SnapshottedOCIArchive, SnapshottedOCIImage, SourceCAS
from palimpsest_local.oci_store import (
    DerivedLayerOccurrence,
    DerivedLayerReceipt,
    DerivedSquashFSKey,
    MaterializationResult,
    OCIStore,
    parent_chain_digest,
)
from palimpsest_local.oci_worker_protocol import (
    MAX_OCI_WORKER_MESSAGE_BYTES,
    OCI_WORKER_ERROR_CATEGORIES,
    OCI_WORKER_REQUEST_SCHEMA,
    OCI_WORKER_RESPONSE_SCHEMA,
    OCIWorkerProtocolError,
    OCIWorkerRequest,
    OCIWorkerResponse,
)
from palimpsest_local.state import StatePaths, init_resolved_roots


def _digest(character: str) -> str:
    return f"sha256:{character * 64}"


def _request() -> OCIWorkerRequest:
    occurrence = DerivedLayerOccurrence(
        source_snapshot_binding_digest=_digest("a"),
        source_image_digest=_digest("b"),
        ordinal=0,
        media_type=OCI_LAYER_MEDIA_TYPE,
        compressed_digest=_digest("c"),
        compressed_size=123,
        diff_id=_digest("d"),
    )
    identity = SquashFSToolchainIdentity("4.7.5", _digest("e"), (_digest("f"),))
    toolchain = VerifiedSquashFSToolchain(identity, Path("/usr/bin/mksquashfs"), ())
    key = DerivedSquashFSKey.for_occurrence(
        occurrence,
        parent_chain_digest=_digest("0"),
        intake_policy_id=LAYER_INTAKE_POLICY_ID,
        intake_policy_fingerprint=DEFAULT_LAYER_CONVERSION_LIMITS.fingerprint,
        pack_policy_id=SQUASHFS_PACK_POLICY_ID,
        pack_policy_fingerprint=DEFAULT_SQUASHFS_PACK_POLICY.fingerprint,
        toolchain=toolchain,
    )
    source = ProvenanceSource(
        registry="registry.example.com",
        repository="team/app",
        requested_reference=f"registry.example.com/team/app@{_digest('1')}",
        index_descriptor=None,
        manifest_descriptor=Descriptor(OCI_IMAGE_MANIFEST_MEDIA_TYPE, _digest("1"), 100),
        config_descriptor=Descriptor(OCI_IMAGE_CONFIG_MEDIA_TYPE, _digest("2"), 50),
        platform=Platform("linux", "amd64"),
    )
    return OCIWorkerRequest(
        nonce=str(uuid.uuid4()),
        config_root=Path("/var/lib/palimpsest-config"),
        state_root=Path("/var/lib/palimpsest-state"),
        expected_store_id="oci-store-v1:" + "3" * 64,
        source_cas_root=Path("/var/lib/palimpsest-source"),
        expected_source_cas_id="source-cas-v1:" + "4" * 64,
        source=source,
        occurrence=occurrence,
        key=key,
        key_digest=key.digest,
        packer_path=Path("/usr/bin/mksquashfs"),
        packer_sha256=identity.executable_digest.removeprefix("sha256:"),
        cpu_limit_seconds=30,
    )


def _result(request: OCIWorkerRequest) -> MaterializationResult:
    return MaterializationResult(
        receipt=DerivedLayerReceipt(
            store_id=request.expected_store_id,
            occurrence_digest=_digest("5"),
            record_digest=_digest("6"),
            key_digest=request.key_digest,
            source_snapshot_binding_digest=request.occurrence.source_snapshot_binding_digest,
            source_image_digest=request.occurrence.source_image_digest,
            ordinal=request.occurrence.ordinal,
            image_digest=_digest("7"),
            image_size=4096,
        ),
        cache_result="cold_miss",
    )


def _materialization_fixture(
    tmp_path: Path,
    *,
    architecture: str = "amd64",
    acquisition: bool = False,
    indexed: bool = False,
    repeated: bool = False,
    process_config: dict | None = None,
) -> SimpleNamespace:
    def tar_payload(name: str, content: bytes) -> bytes:
        layer_stream = io.BytesIO()
        member = tarfile.TarInfo(name)
        member.mode = 0o644
        member.size = len(content)
        with tarfile.open(fileobj=layer_stream, mode="w", format=tarfile.PAX_FORMAT) as archive:
            archive.addfile(member, io.BytesIO(content))
        return layer_stream.getvalue()

    layer_payload = tar_payload("value", b"fixture")

    layout = tmp_path / "layout"
    blobs = layout / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")

    def add_blob(payload: bytes, media_type: str) -> Descriptor:
        descriptor = Descriptor(
            media_type=media_type,
            digest=f"sha256:{hashlib.sha256(payload).hexdigest()}",
            size=len(payload),
        )
        (blobs / descriptor.digest.removeprefix("sha256:")).write_bytes(payload)
        return descriptor

    layer = add_blob(layer_payload, OCI_LAYER_MEDIA_TYPE)
    layers = [layer]
    if repeated:
        upper = add_blob(tar_payload("upper", b"second layer"), OCI_LAYER_MEDIA_TYPE)
        layers = [layer, upper, layer]
    config_payload = json.dumps(
        {
            "architecture": architecture,
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [item.digest for item in layers]},
            **({"config": process_config} if process_config is not None else {}),
        },
        separators=(",", ":"),
    ).encode()
    config = add_blob(config_payload, OCI_IMAGE_CONFIG_MEDIA_TYPE)
    manifest_payload = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": OCI_IMAGE_MANIFEST_MEDIA_TYPE,
            "config": config.to_dict(),
            "layers": [item.to_dict() for item in layers],
        },
        separators=(",", ":"),
    ).encode()
    manifest = add_blob(manifest_payload, OCI_IMAGE_MANIFEST_MEDIA_TYPE)
    root = manifest
    if indexed:
        root = add_blob(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "mediaType": OCI_IMAGE_INDEX_MEDIA_TYPE,
                    "manifests": [{**manifest.to_dict(), "platform": {"os": "linux", "architecture": architecture}}],
                },
                separators=(",", ":"),
            ).encode(),
            OCI_IMAGE_INDEX_MEDIA_TYPE,
        )
    (layout / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [root.to_dict()]}, separators=(",", ":")),
        encoding="utf-8",
    )

    source_cas_root = tmp_path / "source-cas"
    cas = SourceCAS(source_cas_root)
    reference = OCIImageRef(
        registry="registry.example.com",
        repository="team/app",
        requested_reference="registry.example.com/team/app:latest",
    )
    source = LocalLayoutSource.parse(f"oci-layout://{layout}@{root.digest}")
    if acquisition:
        image = source.snapshot_acquisition(reference, cas, platform=f"linux/{architecture}")
    else:
        image = source.snapshot(reference, cas)
    roots = init_resolved_roots(StatePaths(tmp_path / "config", tmp_path / "state"))
    store = OCIStore(roots)
    packer = (tmp_path / "mksquashfs").resolve()
    packer.write_bytes(b"fixture-mksquashfs")
    packer.chmod(0o500)
    executable_digest = f"sha256:{hashlib.sha256(packer.read_bytes()).hexdigest()}"
    identity = SquashFSToolchainIdentity("4.7.5", executable_digest, ())
    toolchain = VerifiedSquashFSToolchain(identity, packer, ())
    return SimpleNamespace(
        cas=cas,
        image=image,
        source=source,
        reference=reference,
        packer=packer,
        roots=roots,
        source_cas_root=source_cas_root,
        store=store,
        toolchain=toolchain,
    )


def _fixture_worker_request(
    fixture: SimpleNamespace,
    pack_profile: SquashFSPackProfile = SquashFSPackProfile.CANONICAL,
    *,
    ordinal: int = 0,
) -> OCIWorkerRequest:
    occurrence = DerivedLayerOccurrence.from_image(fixture.image, ordinal)
    key = DerivedSquashFSKey.for_occurrence(
        occurrence,
        parent_chain_digest=parent_chain_digest(fixture.image, ordinal),
        intake_policy_id=LAYER_INTAKE_POLICY_ID,
        intake_policy_fingerprint=DEFAULT_LAYER_CONVERSION_LIMITS.fingerprint,
        pack_policy_id=SQUASHFS_PACK_POLICY_ID,
        pack_policy_fingerprint=pack_profile.policy.fingerprint,
        toolchain=fixture.toolchain,
    )
    return OCIWorkerRequest(
        nonce=str(uuid.uuid4()),
        config_root=fixture.roots.config,
        state_root=fixture.roots.state,
        expected_store_id=fixture.store.identity,
        source_cas_root=fixture.source_cas_root,
        expected_source_cas_id=fixture.cas.identity,
        source=fixture.image.image.source,
        occurrence=occurrence,
        key=key,
        key_digest=key.digest,
        packer_path=fixture.packer,
        packer_sha256=fixture.toolchain.identity.executable_digest.removeprefix("sha256:"),
        cpu_limit_seconds=30,
        pack_profile=pack_profile,
    )


def _minimal_squashfs() -> bytes:
    payload = b"payload" + b"\0" * 57
    bytes_used = 96 + len(payload)
    image_size = ((bytes_used + 511) // 512) * 512
    superblock = struct.pack(
        "<5I6H8Q",
        0x73717368,
        1,
        0,
        131072,
        0,
        6,  # SquashFS zstd compressor ID, required by the actual pack verifier.
        17,
        0,
        1,
        4,
        0,
        0,
        bytes_used,
        144,
        2**64 - 1,
        96,
        112,
        2**64 - 1,
        2**64 - 1,
    )
    return superblock + payload + b"\0" * (image_size - bytes_used)


@pytest.mark.parametrize("indexed", [False, True])
def test_acquisition_amd64_reconstructs_native_identical_graph_binding_and_wire(tmp_path, indexed):
    fixture = _materialization_fixture(tmp_path, acquisition=True, indexed=indexed, repeated=True)
    acquisition = fixture.image
    request = _fixture_worker_request(fixture, ordinal=2)
    native = fixture.source.snapshot(fixture.reference, fixture.cas)
    fixture.image = native
    native_request = replace(_fixture_worker_request(fixture, ordinal=2), nonce=request.nonce)

    assert isinstance(acquisition, SnapshottedOCIArchive)
    assert isinstance(native, SnapshottedOCIImage)
    assert acquisition.image.canonical_bytes() == native.image.canonical_bytes()
    assert acquisition.image.source.to_dict() == native.image.source.to_dict()
    assert acquisition.image.digest == native.image.digest
    assert acquisition.to_dict() == native.to_dict()
    assert request.to_json_bytes() == native_request.to_json_bytes()
    reconstructed = worker._reconstruct_image(request, fixture.cas)
    assert isinstance(reconstructed, SnapshottedOCIImage)
    assert reconstructed.to_dict() == acquisition.to_dict()


@pytest.mark.parametrize("indexed", [False, True])
def test_arm_worker_reconstructs_complete_original_graph_and_stages_every_occurrence(tmp_path, indexed):
    fixture = _materialization_fixture(
        tmp_path,
        architecture="arm64",
        acquisition=True,
        indexed=indexed,
        repeated=True,
        process_config={"Env": ["LANG=C"], "User": "123:456", "WorkingDir": "/work"},
    )
    reconstructed = []
    staged_payloads = []
    for ordinal in range(3):
        request = _fixture_worker_request(fixture, ordinal=ordinal)
        request = OCIWorkerRequest.from_json_bytes(request.to_json_bytes())
        snapshot = worker._reconstruct_image(request, fixture.cas)
        assert isinstance(snapshot, SnapshottedOCIArchive)
        assert snapshot.to_dict() == fixture.image.to_dict()
        assert snapshot.image.platform == Platform("linux", "arm64")
        assert snapshot.image.config.process == fixture.image.image.config.process
        assert snapshot.image.config.process.argv == ()
        assert DerivedLayerOccurrence.from_image(snapshot, ordinal) == request.occurrence
        with fixture.cas.lease_layer(snapshot, ordinal) as source, worker.stage_layer(source) as staged:
            assert staged.receipt.ordinal == ordinal
            assert staged.receipt.diff_id == snapshot.image.layers[ordinal].diff_id
            name = "upper" if ordinal == 1 else "value"
            entry = next(entry for entry in staged.changeset.entries if entry.path == name)
            with staged.lease_regular_payload(entry.payload) as payload:
                staged_payloads.append(payload.read(4096))
        reconstructed.append(snapshot)
    assert staged_payloads == [b"fixture", b"second layer", b"fixture"]
    assert reconstructed[0].layers[0] == reconstructed[0].layers[2]
    assert fixture.image.root.descriptor == (
        fixture.image.image.index_descriptor or fixture.image.image.manifest_descriptor
    )


@pytest.mark.parametrize(
    "tampering",
    [
        "platform",
        "root",
        "manifest",
        "config",
        "reference",
        "cas",
        "image",
        "binding",
        "ordinal",
        "layer",
        "diffid",
        "parent",
    ],
)
def test_arm_cold_worker_rejects_changed_authority_before_staging_or_publication(tmp_path, monkeypatch, tampering):
    fixture = _materialization_fixture(tmp_path, architecture="arm64", acquisition=True, indexed=True, repeated=True)
    request = _fixture_worker_request(fixture)
    if tampering == "platform":
        request = replace(request, source=replace(request.source, platform=Platform("linux", "amd64")))
    elif tampering == "root":
        request = replace(request, source=replace(request.source, index_descriptor=None))
    elif tampering == "manifest":
        request = replace(
            request,
            source=replace(
                request.source,
                manifest_descriptor=replace(request.source.manifest_descriptor, digest=_digest("1")),
            ),
        )
    elif tampering == "config":
        request = replace(
            request,
            source=replace(
                request.source,
                config_descriptor=replace(request.source.config_descriptor, digest=_digest("1")),
            ),
        )
    elif tampering == "reference":
        request = replace(
            request,
            source=replace(request.source, requested_reference="registry.example.com/team/app:other"),
        )
    elif tampering == "cas":
        request = replace(request, expected_source_cas_id="source-cas-v1:" + "0" * 64)
    elif tampering in {"image", "binding", "ordinal", "layer", "diffid"}:
        fields = {
            "image": {"source_image_digest": _digest("1")},
            "binding": {"source_snapshot_binding_digest": _digest("1")},
            "ordinal": {"ordinal": 3},
            "layer": {"compressed_digest": _digest("1")},
            "diffid": {"diff_id": _digest("1")},
        }[tampering]
        occurrence = replace(request.occurrence, **fields)
        key = DerivedSquashFSKey.for_occurrence(
            occurrence,
            parent_chain_digest=request.key.parent_chain_digest,
            intake_policy_id=LAYER_INTAKE_POLICY_ID,
            intake_policy_fingerprint=DEFAULT_LAYER_CONVERSION_LIMITS.fingerprint,
            pack_policy_id=SQUASHFS_PACK_POLICY_ID,
            pack_policy_fingerprint=request.pack_profile.policy.fingerprint,
            toolchain=fixture.toolchain,
        )
        request = replace(request, occurrence=occurrence, key=key, key_digest=key.digest)
    elif tampering == "parent":
        key = replace(request.key, parent_chain_digest=_digest("1"))
        request = replace(request, key=key, key_digest=key.digest)

    def unexpected(*args, **kwargs):
        pytest.fail("changed cold-worker authority reached layer staging or publication")

    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *args, **kwargs: fixture.toolchain)
    monkeypatch.setattr(worker, "stage_layer", unexpected)
    monkeypatch.setattr(oci_store.ArtifactStore, "publish_squashfs", unexpected)
    with pytest.raises(ArtifactValidationError):
        worker._materialize(OCIWorkerRequest.from_json_bytes(request.to_json_bytes()))


@pytest.mark.parametrize("tampering", ["none", "source", "binding", "parent", "missing-source"])
def test_warm_worker_authenticates_source_graph_and_parent_context_before_cache(
    tmp_path, monkeypatch, tampering
) -> None:
    from test_oci_store import _receipts

    fixture = _materialization_fixture(tmp_path, acquisition=True, repeated=True)
    request = _fixture_worker_request(fixture, ordinal=2)
    image = _minimal_squashfs()

    @contextmanager
    def produce():
        intake, packed = _receipts(request.occurrence, image)
        identity = fixture.toolchain.identity
        packed = replace(
            packed,
            packer_version=identity.version,
            packer_sha256=identity.executable_digest.removeprefix("sha256:"),
            toolchain_fingerprint=identity.fingerprint,
            toolchain_dependency_digests=identity.dependency_digests,
        )
        leased = LeasedSquashFS(io.BytesIO(image), packed)
        try:
            yield intake, leased
        finally:
            failure = leased._close()
            if failure is not None:
                raise failure

    # A real persisted derived record exists before the worker is called.
    if tampering == "parent":
        key = replace(request.key, parent_chain_digest=_digest("1"))
        request = replace(request, key=key, key_digest=key.digest)
    fixture.store.materialize(request.occurrence, request.key, produce)
    if tampering == "source":
        request = replace(
            request,
            source=replace(
                request.source,
                config_descriptor=replace(request.source.config_descriptor, digest=_digest("1")),
            ),
        )
    elif tampering == "binding":
        request = replace(request, occurrence=replace(request.occurrence, source_snapshot_binding_digest=_digest("1")))
    elif tampering == "missing-source":
        manifest_hex = fixture.image.manifest.descriptor.digest.removeprefix("sha256:")
        path = fixture.source_cas_root / "blobs" / "sha256" / manifest_hex
        path.unlink()

    def unexpected(*args, **kwargs):
        pytest.fail("warm worker attempted staging or publication")

    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *args, **kwargs: fixture.toolchain)
    monkeypatch.setattr(worker, "stage_layer", unexpected)
    monkeypatch.setattr(oci_store.ArtifactStore, "publish_squashfs", unexpected)
    if tampering == "none":
        result = worker._materialize(request)
        assert result.cache_result == "warm_hit"
    else:
        with pytest.raises(ArtifactValidationError):
            worker._materialize(request)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="spoofing sys.platform makes SourceCAS issue Linux openat2 syscall numbers, killing the interpreter on Darwin",
)
@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
def test_acquisition_hard_layer_request_binds_exact_graph_and_occurrence(tmp_path, monkeypatch, architecture):
    fixture = _materialization_fixture(
        tmp_path, architecture=architecture, acquisition=True, indexed=True, repeated=True
    )
    observed = []

    def exchange(request, **kwargs):
        snapshot = worker._reconstruct_image(OCIWorkerRequest.from_json_bytes(request.to_json_bytes()), fixture.cas)
        with (
            fixture.cas.lease_layer(snapshot, request.occurrence.ordinal) as source,
            worker.stage_layer(source) as staged,
        ):
            assert staged.receipt.diff_id == fixture.image.image.layers[2].diff_id
            entry = next(entry for entry in staged.changeset.entries if entry.path == "value")
            with staged.lease_regular_payload(entry.payload) as payload:
                assert payload.read(4096) == b"fixture"
        observed.append(request)
        response = OCIWorkerResponse(request.nonce, request.digest, "succeeded", _result(request), None)
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer.sys, "platform", "linux")
    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    result = materializer.materialize_layer_hard(
        fixture.image,
        2,
        source_cas_root=fixture.source_cas_root,
        roots=fixture.roots,
        store=fixture.store,
        packer_path=fixture.packer,
        toolchain=fixture.toolchain,
    )
    assert len(observed) == 1
    assert observed[0].source.platform == Platform("linux", architecture)
    assert observed[0].occurrence == DerivedLayerOccurrence.from_image(fixture.image, 2)
    assert result.receipt.source_snapshot_binding_digest == fixture.image.binding_digest
    assert result.receipt.ordinal == 2


def test_arm_image_materialization_uses_real_cold_store_and_ordered_occurrence_receipts(tmp_path, monkeypatch):
    fixture = _materialization_fixture(
        tmp_path,
        architecture="arm64",
        acquisition=True,
        indexed=True,
        repeated=True,
        process_config={"Env": ["VALUE=original"], "WorkingDir": "/work", "User": "123:456"},
    )
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.chdir(scratch)
    packed_ordinals = []

    @contextmanager
    def packed_fixture(staged, **kwargs):
        # Only the external packer is substituted. CAS reconstruction, layer
        # intake, recipe validation, artifact publication and receipts are real.
        packed_ordinals.append(staged.receipt.ordinal)
        image = _minimal_squashfs()
        identity = fixture.toolchain.identity
        receipt = PackedSquashFSReceipt(
            policy_id=SQUASHFS_PACK_POLICY_ID,
            policy_fingerprint=kwargs["policy"].fingerprint,
            source_ordinal=staged.receipt.ordinal,
            source_diff_id=staged.receipt.diff_id,
            normalized_tar_digest=_digest("8"),
            normalized_tar_size=staged.receipt.uncompressed_size,
            entries=staged.receipt.members,
            packer_version=identity.version,
            packer_sha256=identity.executable_digest.removeprefix("sha256:"),
            image_digest=f"sha256:{hashlib.sha256(image).hexdigest()}",
            image_size=len(image),
            structural_verifier=SQUASHFS_STRUCTURAL_VERIFIER_ID,
            toolchain_fingerprint=identity.fingerprint,
            toolchain_dependency_digests=identity.dependency_digests,
        )
        with tempfile.TemporaryFile(mode="w+b") as stream:
            stream.write(image)
            stream.seek(0)
            packed = LeasedSquashFS(stream, receipt)
            try:
                yield packed
            finally:
                packed._close()

    def materialize(selected, ordinal, **kwargs):
        assert selected is fixture.image
        return worker._materialize(_fixture_worker_request(fixture, ordinal=ordinal))

    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *args, **kwargs: fixture.toolchain)
    monkeypatch.setattr(worker, "pack_staged_squashfs", packed_fixture)
    monkeypatch.setattr(materializer, "materialize_layer_hard", materialize)
    callbacks = []
    receipt = materializer.materialize_image_hard(
        fixture.image,
        source_cas_root=fixture.source_cas_root,
        roots=fixture.roots,
        store=fixture.store,
        packer_path=fixture.packer,
        toolchain=fixture.toolchain,
        on_layer=lambda result: callbacks.append(result.receipt.ordinal),
    )
    assert packed_ordinals == [0, 1, 2]
    assert callbacks == [0, 1, 2]
    assert [result.cache_result for result in receipt.results] == ["cold_miss", "cold_miss", "cold_miss"]
    assert receipt.platform_os == "linux"
    assert receipt.platform_architecture == "arm64"
    assert receipt.root_descriptor == fixture.image.root.descriptor
    assert receipt.config_descriptor == fixture.image.config.descriptor
    assert receipt.layer_descriptors == tuple(item.descriptor for item in fixture.image.layers)
    assert receipt.layer_diff_ids == fixture.image.image.config.diff_ids
    assert receipt.process == fixture.image.image.config.process
    assert not receipt.process.bootable
    assert receipt.process.cwd == "/work"
    assert receipt.process.user.to_dict() == {"user": "123", "group": "456"}
    assert ("VALUE", "original") in receipt.process.environment
    assert receipt.results[0].receipt.key_digest != receipt.results[2].receipt.key_digest
    assert receipt.results[0].receipt.occurrence_digest != receipt.results[2].receipt.occurrence_digest
    fixture.store.validate_receipt_occurrences(
        tuple(result.receipt for result in receipt.results),
        tuple(DerivedLayerOccurrence.from_image(fixture.image, ordinal) for ordinal in range(3)),
    )
    for unsupported in (("windows", "arm64"), ("linux", "riscv64")):
        with pytest.raises(OCIHardWorkerError, match="platform is unsupported"):
            replace(receipt, platform_os=unsupported[0], platform_architecture=unsupported[1])


def test_request_and_success_response_round_trip_as_canonical_json() -> None:
    request = _request()
    response = OCIWorkerResponse(request.nonce, request.digest, "succeeded", _result(request), None)

    assert OCIWorkerRequest.from_json_bytes(request.to_json_bytes()) == request
    assert OCIWorkerResponse.from_json_bytes(response.to_json_bytes()) == response
    assert response.schema == OCI_WORKER_RESPONSE_SCHEMA
    assert response.to_dict()["failure_stage"] is None
    assert response.to_dict()["failure_errno"] is None
    assert (
        request.to_json_bytes()
        == json.dumps(request.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    )


@pytest.mark.parametrize(
    "payload",
    [
        b'{"a":1,"a":2}',
        b'{"value":NaN}',
        b'{"value":Infinity}',
        b"\xff",
        b" " + _request().to_json_bytes(),
        b"[" * 20 + b"0" + b"]" * 20,
        b"x" * (MAX_OCI_WORKER_MESSAGE_BYTES + 1),
    ],
)
def test_request_rejects_duplicate_nonfinite_noncanonical_deep_and_oversize_json(payload: bytes) -> None:
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerRequest.from_json_bytes(payload)


def test_request_rejects_unknown_fields_and_digest_or_path_tampering() -> None:
    request = _request()
    unknown = request.to_dict()
    unknown["unexpected"] = True
    bad_digest = request.to_dict()
    bad_digest["key"]["digest"] = _digest("9")
    bad_path = request.to_dict()
    bad_path["roots"]["state"] = "/var/lib/../tmp"
    bad_context = request.to_dict()
    bad_context["key"]["value"]["parent_chain_digest"] = _digest("9")

    for value in (unknown, bad_digest, bad_path, bad_context):
        with pytest.raises(OCIWorkerProtocolError):
            OCIWorkerRequest.from_dict(value)


def test_request_rejects_parentless_legacy_recipe_even_with_matching_digest() -> None:
    value = _request().to_dict()
    legacy = dict(value["key"]["value"])
    legacy["domain"] = "palimpsest.oci-derived-recipe.v1"
    del legacy["parent_chain_digest"]
    parsed = DerivedSquashFSKey.from_dict(legacy)
    value["key"] = {"digest": parsed.digest, "value": legacy}
    with pytest.raises(OCIWorkerProtocolError, match="key"):
        OCIWorkerRequest.from_dict(value)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("intake_policy_id", "historical-intake"),
        ("intake_policy_fingerprint", _digest("1")),
        ("normalization_contract_id", "palimpsest.oci-changeset-normalization.v2"),
        ("tar_emission_contract_id", "historical-emission"),
        ("packer_contract_id", "historical-packer"),
        ("structural_verifier", "palimpsest.squashfs-superblock.v2"),
    ],
)
def test_worker_request_rejects_unsupported_semantic_contract_even_with_matching_digest(field, value) -> None:
    request = _request()
    key = replace(request.key, **{field: value})
    wire = request.to_dict()
    wire["key"] = {"digest": key.digest, "value": key.to_dict()}
    assert DerivedSquashFSKey.from_dict(key.to_dict()) == key
    with pytest.raises(OCIWorkerProtocolError, match="contracts"):
        OCIWorkerRequest.from_dict(wire)


def test_fixed_pack_profiles_preserve_default_and_separate_recipe_authority():
    canonical = _request()
    assert canonical.pack_profile is SquashFSPackProfile.CANONICAL
    assert canonical.key.pack_policy_fingerprint == SquashFSPackPolicy().fingerprint
    assert DEFAULT_SQUASHFS_PACK_POLICY.packer_timeout_seconds == 120.0
    assert SERVICE_IMAGE_SQUASHFS_PACK_POLICY == replace(SquashFSPackPolicy(), packer_timeout_seconds=900.0)
    service_key = replace(canonical.key, pack_policy_fingerprint=SERVICE_IMAGE_SQUASHFS_PACK_POLICY.fingerprint)
    service = replace(
        canonical, pack_profile=SquashFSPackProfile.SERVICE_IMAGE, key=service_key, key_digest=service_key.digest
    )
    assert service_key.digest != canonical.key.digest
    assert replace(service, cpu_limit_seconds=1).key == replace(service, cpu_limit_seconds=3600).key
    assert service.to_dict()["pack_profile"] == "service-image"
    assert OCIWorkerRequest.from_json_bytes(service.to_json_bytes()) == service
    assert service.schema == OCI_WORKER_REQUEST_SCHEMA == "palimpsest.oci-materialize-worker-request.v3"


@pytest.mark.parametrize("profile", [None, True, [], {}, "unknown", "unbounded", 900, float("inf")])
def test_request_rejects_unknown_or_unbounded_pack_profiles(profile):
    value = _request().to_dict()
    value["pack_profile"] = profile
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerRequest.from_dict(value)


def test_request_rejects_profile_key_mismatch_old_schema_and_freeform_timeout():
    mismatch = _request().to_dict()
    mismatch["pack_profile"] = "service-image"
    old = _request().to_dict()
    old["schema"] = "palimpsest.oci-materialize-worker-request.v2"
    missing = _request().to_dict()
    del missing["pack_profile"]
    arbitrary = _request().to_dict()
    arbitrary["packer_timeout_seconds"] = 3600
    for value in (mismatch, old, missing, arbitrary):
        with pytest.raises(OCIWorkerProtocolError):
            OCIWorkerRequest.from_dict(value)


def test_v4_failed_response_exposes_only_allowlisted_fixed_resource_facts() -> None:
    request = _request()
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "resource",
        failure_stage="packer-final-spawn",
        failure_errno=errno.EAGAIN,
    )

    assert OCIWorkerResponse.from_json_bytes(response.to_json_bytes()) == response
    assert "/" not in response.to_json_bytes().decode()
    with pytest.raises(OCIWorkerProtocolError):
        replace(response, error_category="/tmp/private-detail")


@pytest.mark.parametrize("version", ["v2", "v3"])
def test_response_rejects_obsolete_wire_versions(version: str) -> None:
    request = _request()
    response = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "resource")
    value = response.to_dict()
    value["schema"] = "palimpsest.oci-materialize-worker-response." + version
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())
    with pytest.raises(OCIWorkerProtocolError):
        replace(response, schema=value["schema"])


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("failure_stage", "unknown-stage"),
        ("failure_stage", True),
        ("failure_stage", {}),
        ("failure_errno", True),
        ("failure_errno", errno.EACCES),
        ("failure_errno", {}),
    ],
)
def test_v4_response_rejects_unknown_boolean_and_object_failure_facts(field, value) -> None:
    request = _request()
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "resource",
        failure_stage="source",
    )
    payload = response.to_dict()
    payload[field] = value

    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(
            json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("failure_stage", []),
        ("failure_stage", {}),
        ("failure_errno", []),
        ("failure_errno", {}),
    ],
)
def test_response_constructor_rejects_unhashable_failure_facts_with_path_free_typed_error(field, value) -> None:
    arguments = {"failure_stage": "source", "failure_errno": None}
    arguments[field] = value

    with pytest.raises(OCIWorkerProtocolError) as raised:
        OCIWorkerResponse(
            _request().nonce,
            _digest("9"),
            "failed",
            None,
            "resource",
            **arguments,
        )

    assert "/" not in str(raised.value)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.update(extra=None),
        lambda value: value.update(schema="palimpsest.oci-materialize-worker-response.v1"),
        lambda value: value.update(schema="palimpsest.oci-materialize-worker-response.v99"),
        lambda value: value.update(schema={}),
        lambda value: value.update(error_category="pack", failure_stage="packing"),
        lambda value: value.update(failure_stage=None, failure_errno=errno.ENOMEM),
    ],
)
def test_response_rejects_extra_unknown_schema_and_wrong_fact_combinations(mutate) -> None:
    request = _request()
    value = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "resource").to_dict()
    mutate(value)

    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(
            json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        )


def test_materialize_layer_hard_rejects_valid_success_with_resource_details(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")

    def exchange(request: OCIWorkerRequest, **_kwargs):
        value = OCIWorkerResponse(request.nonce, request.digest, "succeeded", _result(request), None).to_dict()
        value["failure_stage"] = "source"
        payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        return payload, 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError) as raised:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
        )

    assert raised.value.code == "oci-worker-protocol"
    assert "response is invalid" in str(raised.value)


def test_response_rejects_noncanonical_json_and_missing_code_field() -> None:
    request = _request()
    response = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "resource")
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(b" " + response.to_json_bytes())

    missing = response.to_dict()
    del missing["failure_code"]
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(json.dumps(missing, sort_keys=True, separators=(",", ":")).encode())


def test_response_request_binding_fields_remain_exact() -> None:
    request = _request()
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "resource",
        failure_stage="source",
        failure_errno=errno.ENOMEM,
    )
    decoded = OCIWorkerResponse.from_json_bytes(response.to_json_bytes())

    assert decoded.nonce == request.nonce
    assert decoded.request_digest == request.digest
    materializer._validate_worker_response_binding(decoded, request)
    for tampered in (
        replace(decoded, nonce=str(uuid.uuid4())),
        replace(decoded, request_digest=_digest("9")),
    ):
        with pytest.raises(OCIHardWorkerError, match="response binding is invalid"):
            materializer._validate_worker_response_binding(tampered, request)


@pytest.mark.parametrize("tampered_field", ["nonce", "request_digest"])
def test_materialize_layer_hard_rejects_tampered_detailed_failure_before_rendering(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tampered_field: str,
) -> None:
    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")

    def exchange(request: OCIWorkerRequest, **_kwargs):
        response = OCIWorkerResponse(
            nonce=str(uuid.uuid4()) if tampered_field == "nonce" else request.nonce,
            request_digest=_digest("9") if tampered_field == "request_digest" else request.digest,
            status="failed",
            result=None,
            error_category="resource",
            failure_stage="packer-dependency-inspection",
            failure_errno=errno.ENOMEM,
        )
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError) as raised:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
        )

    assert raised.value.code == "oci-worker-protocol"
    assert "response binding is invalid" in str(raised.value)
    assert "dependency inspection" not in str(raised.value)
    assert "ENOMEM" not in str(raised.value)


def test_materialize_layer_hard_accepts_bound_detailed_failure_and_renders_fixed_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")

    def exchange(request: OCIWorkerRequest, **_kwargs):
        response = OCIWorkerResponse(
            nonce=request.nonce,
            request_digest=request.digest,
            status="failed",
            result=None,
            error_category="resource",
            failure_stage="packer-dependency-inspection",
            failure_errno=errno.ENOMEM,
        )
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError) as raised:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
        )

    assert raised.value.code == "oci-worker-resource"
    assert "dependency inspection" in str(raised.value)
    assert "ENOMEM" in str(raised.value)


def test_parent_worker_boundary_starts_a_new_session_and_binds_stdin(tmp_path: Path) -> None:
    request = _request()
    script = (
        "import json,os,sys; data=sys.stdin.buffer.read(); "
        "sys.stdout.write(json.dumps({'bytes':len(data),'pid':os.getpid(),'pgrp':os.getpgrp()}))"
    )

    output, return_code, process = materializer._spawn_and_exchange(
        request,
        scratch=tmp_path,
        timeout_seconds=2,
        grace_seconds=0.2,
        command=(sys.executable, "-c", script),
    )

    value = json.loads(output)
    assert return_code == 0
    assert value == {"bytes": len(request.to_json_bytes()), "pid": process.pid, "pgrp": process.pid}


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="anonymous tempfile FD paths require Linux procfs")
def test_worker_anonymous_spool_stays_on_private_service_filesystem(tmp_path: Path) -> None:
    script = (
        "import os,sys,tempfile,hashlib; from pathlib import Path; "
        "sys.stdin.buffer.read(); "
        "spool=tempfile.TemporaryFile(); "
        "actual=Path(os.readlink('/proc/self/fd/'+str(spool.fileno())).removesuffix(' (deleted)')); "
        "assert actual.parent.samefile(Path.cwd()), 'private spool escaped service scratch'; "
        "spool.write(b'private captured payload'); spool.flush(); os.fsync(spool.fileno()); "
        "spool.seek(0); print(hashlib.sha256(spool.read()).hexdigest()); spool.close()"
    )
    output, return_code, process = materializer._spawn_and_exchange(
        _request(),
        scratch=tmp_path,
        timeout_seconds=5,
        grace_seconds=0.1,
        command=(sys.executable, "-I", "-c", script),
    )
    assert return_code == 0
    assert output.decode().strip() == hashlib.sha256(b"private captured payload").hexdigest()
    assert process.poll() == 0


@pytest.mark.parametrize("number", [errno.EAGAIN, errno.ENOMEM, errno.EACCES, errno.ENOENT])
def test_worker_spawn_classifies_only_known_resource_errors(tmp_path, monkeypatch, number):
    calls = []

    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise OSError(number, "/private/host/detail")

    monkeypatch.setattr(materializer.subprocess, "Popen", fail)
    with pytest.raises(OCIHardWorkerError) as raised:
        materializer._spawn_and_exchange(_request(), scratch=tmp_path, timeout_seconds=1, grace_seconds=0.1)
    resource = number in {errno.EAGAIN, errno.ENOMEM}
    assert raised.value.code == ("oci-worker-resource" if resource else "oci-worker-spawn")
    assert "/private/host/detail" not in str(raised.value)
    if resource:
        assert errno.errorcode[number] in str(raised.value)
        assert "no automatic retry or limit change" in str(raised.value)
    assert len(calls) == 1 and calls[0]["start_new_session"] is True


@pytest.mark.parametrize("failed_start", [1, 2])
def test_partial_helper_start_failure_reaps_owned_worker(tmp_path, monkeypatch, failed_start):
    original_start = materializer.threading.Thread.start
    starts = []

    def start(thread):
        starts.append(thread)
        if len(starts) == failed_start:
            raise RuntimeError("can't start new thread")
        return original_start(thread)

    monkeypatch.setattr(materializer.threading.Thread, "start", start)
    with pytest.raises(materializer._WorkerBoundaryFailure) as raised:
        materializer._spawn_and_exchange(
            _request(),
            scratch=tmp_path,
            timeout_seconds=2,
            grace_seconds=0.5,
            command=(sys.executable, "-c", "import sys,time;sys.stdin.buffer.read();time.sleep(30)"),
        )
    failure = raised.value
    assert failure.code == "oci-worker-resource" and failure.reaped
    assert failure.process.poll() is not None
    assert failure.process.stdin.closed and failure.process.stdout.closed
    assert all(not thread.is_alive() for thread in starts)


def test_helper_constructor_failure_also_reaps_owned_worker(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise MemoryError

    monkeypatch.setattr(materializer.threading, "Thread", fail)
    with pytest.raises(materializer._WorkerBoundaryFailure) as raised:
        materializer._spawn_and_exchange(
            _request(),
            scratch=tmp_path,
            timeout_seconds=2,
            grace_seconds=0.5,
            command=(sys.executable, "-c", "import time;time.sleep(30)"),
        )
    assert raised.value.reaped and raised.value.process.poll() is not None
    assert raised.value.process.stdin.closed and raised.value.process.stdout.closed


def test_interrupted_start_after_actual_thread_creation_reaps_and_joins(tmp_path, monkeypatch):
    original_start = materializer.threading.Thread.start
    original_spawn = materializer.subprocess.Popen
    processes = []
    threads = []

    def spawn(*args, **kwargs):
        process = original_spawn(*args, **kwargs)
        processes.append(process)
        return process

    def start(thread):
        threads.append(thread)
        original_start(thread)
        raise KeyboardInterrupt

    monkeypatch.setattr(materializer.subprocess, "Popen", spawn)
    monkeypatch.setattr(materializer.threading.Thread, "start", start)
    with pytest.raises(KeyboardInterrupt):
        materializer._spawn_and_exchange(
            _request(),
            scratch=tmp_path,
            timeout_seconds=2,
            grace_seconds=0.5,
            command=(sys.executable, "-c", "import time;time.sleep(30)"),
        )
    assert processes[0].poll() is not None
    assert processes[0].stdin.closed and processes[0].stdout.closed
    assert not threads[0].is_alive()


def test_request_serialization_failure_precedes_worker_spawn(tmp_path, monkeypatch):
    def fail(request):
        raise MemoryError

    monkeypatch.setattr(OCIWorkerRequest, "to_json_bytes", fail)
    monkeypatch.setattr(materializer.subprocess, "Popen", lambda *a, **k: pytest.fail("worker spawned"))
    with pytest.raises(MemoryError):
        materializer._spawn_and_exchange(_request(), scratch=tmp_path, timeout_seconds=1, grace_seconds=0.1)


def test_unreaped_helper_failure_retains_process_and_open_pipes(tmp_path, monkeypatch):
    class Process:
        stdin = io.BytesIO()
        stdout = io.BytesIO()

    process = Process()

    def fail(thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(materializer.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(materializer.threading.Thread, "start", fail)
    monkeypatch.setattr(materializer, "_terminate_worker", lambda *a: False)
    with pytest.raises(materializer._WorkerBoundaryFailure) as raised:
        materializer._spawn_and_exchange(_request(), scratch=tmp_path, timeout_seconds=1, grace_seconds=0.1)
    assert raised.value.process is process and not raised.value.reaped
    assert "cleanup is deferred" in str(raised.value)
    assert not process.stdin.closed and not process.stdout.closed


def test_termination_error_during_startup_failure_preserves_unknown_worker_ownership(tmp_path, monkeypatch):
    class Process:
        stdin = io.BytesIO()
        stdout = io.BytesIO()

    process = Process()
    primary = RuntimeError("can't start new thread")

    def fail(thread):
        raise primary

    def cleanup(*args):
        raise OSError(errno.EIO, "uncertain wait")

    monkeypatch.setattr(materializer.subprocess, "Popen", lambda *a, **k: process)
    monkeypatch.setattr(materializer.threading.Thread, "start", fail)
    monkeypatch.setattr(materializer, "_terminate_worker", cleanup)
    with pytest.raises(materializer._WorkerBoundaryFailure) as raised:
        materializer._spawn_and_exchange(_request(), scratch=tmp_path, timeout_seconds=1, grace_seconds=0.1)
    assert raised.value.process is process and not raised.value.reaped
    assert raised.value.__cause__ is primary
    assert not process.stdin.closed and not process.stdout.closed


def test_reaper_start_failure_retains_scratch_but_releases_untransferred_pin(tmp_path, monkeypatch):
    scratch = tmp_path / "owned-scratch"
    scratch.mkdir()
    (scratch / "evidence").write_text("retain")
    descriptor = os.open(scratch, os.O_RDONLY)

    def fail(thread):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(materializer.threading.Thread, "start", fail)
    with pytest.raises(RuntimeError, match="can't start new thread"):
        materializer._background_reap(object(), scratch, descriptor, tmp_path)
    assert (scratch / "evidence").read_text() == "retain"
    with pytest.raises(OSError) as raised:
        os.fstat(descriptor)
    assert raised.value.errno == errno.EBADF


@pytest.mark.parametrize("failure", [RuntimeError("start interrupted"), MemoryError(), KeyboardInterrupt()])
def test_reaper_exception_after_actual_start_does_not_close_transferred_pin(tmp_path, monkeypatch, failure):
    scratch = tmp_path / "owned-scratch"
    scratch.mkdir()
    descriptor = os.open(scratch, os.O_RDONLY)
    release = materializer.threading.Event()
    original_start = materializer.threading.Thread.start
    threads = []
    closed = []

    class Process:
        pid = 12345

        def wait(self):
            assert release.wait(timeout=2)

    def start(thread):
        threads.append(thread)
        original_start(thread)
        raise failure

    def cleanup(path, fd, parent):
        os.fstat(fd)
        closed.append(fd)
        os.close(fd)

    monkeypatch.setattr(materializer.threading.Thread, "start", start)
    monkeypatch.setattr(materializer, "_group_exists", lambda pid: False)
    monkeypatch.setattr(materializer, "_cleanup_scratch", cleanup)
    try:
        with pytest.raises(type(failure)) as raised:
            materializer._background_reap(Process(), scratch, descriptor, tmp_path)
        assert raised.value is failure
        os.fstat(descriptor)
        assert closed == []
    finally:
        release.set()
        for thread in threads:
            thread.join(timeout=2)
    assert closed == [descriptor]
    with pytest.raises(OSError) as raised:
        os.fstat(descriptor)
    assert raised.value.errno == errno.EBADF


@pytest.mark.parametrize("failure_point", ["wait", "group"])
def test_reaper_uncertain_liveness_preserves_scratch_and_releases_pin(tmp_path, monkeypatch, failure_point):
    scratch = tmp_path / "owned-scratch"
    scratch.mkdir()
    descriptor = os.open(scratch, os.O_RDONLY)
    targets = []

    class Thread:
        def __init__(self, *, target, **kwargs):
            targets.append(target)

        def start(self):
            pass

    class Process:
        pid = 12345

        def wait(self):
            if failure_point == "wait":
                raise OSError(errno.EIO, "uncertain wait")

    def group(pid):
        raise OSError(errno.EIO, "uncertain group")

    monkeypatch.setattr(materializer.threading, "Thread", Thread)
    monkeypatch.setattr(materializer, "_group_exists", group)
    monkeypatch.setattr(materializer, "_cleanup_scratch", lambda *a: pytest.fail("scratch deleted"))
    materializer._background_reap(Process(), scratch, descriptor, tmp_path)
    with pytest.raises(OSError, match="uncertain"):
        targets[0]()
    assert scratch.is_dir()
    with pytest.raises(OSError) as raised:
        os.fstat(descriptor)
    assert raised.value.errno == errno.EBADF


@pytest.mark.parametrize(
    ("failure", "category"),
    [
        (OSError(errno.EAGAIN, "private"), "resource"),
        (OSError(errno.ENOMEM, "private"), "resource"),
        (MemoryError(), "resource"),
        (OSError(errno.EACCES, "private"), "internal"),
        (SquashFSPackError("oci-packer-resource", "private"), "resource"),
        (SquashFSPackError("oci-packer-spawn", "private"), "pack"),
    ],
)
def test_worker_resource_classification_is_path_free_and_precise(failure, category):
    assert worker._category(failure) == category


@pytest.mark.parametrize(
    ("failure", "expected_errno"),
    [
        (OSError(errno.EAGAIN, "/private/eagain-secret"), errno.EAGAIN),
        (OSError(errno.ENOMEM, "/private/enomem-secret"), errno.ENOMEM),
        (MemoryError("private-memory-secret"), None),
    ],
)
def test_worker_operation_boundary_preserves_only_actual_resource_errno(failure, expected_errno):
    def fail():
        raise failure

    with pytest.raises(worker._WorkerResourceError) as raised:
        worker._resource_boundary("staging", fail)
    assert worker._failure_details(raised.value, "resource") == ("staging", expected_errno)
    assert "private" not in str(raised.value)


def test_worker_operation_boundary_does_not_reclassify_nonresource_oserror() -> None:
    failure = OSError(errno.EACCES, "/private/access-secret")

    def fail():
        raise failure

    with pytest.raises(OSError) as raised:
        worker._resource_boundary("source", fail)
    assert raised.value is failure


@pytest.mark.parametrize(
    ("failure", "category", "stage", "expected_errno"),
    [
        (OSError(errno.EAGAIN, "/private/limit-secret"), "resource", "limits", errno.EAGAIN),
        (MemoryError("private-limit-secret"), "resource", "limits", None),
        (OSError(errno.EACCES, "/private/limit-secret"), "internal", None, None),
    ],
)
def test_worker_main_writes_v4_fixed_shape_without_exception_text(
    monkeypatch, failure, category, stage, expected_errno
) -> None:
    request = _request()
    output = io.BytesIO()

    def fail(_seconds):
        raise failure

    monkeypatch.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(request.to_json_bytes())))
    monkeypatch.setattr(worker.sys, "stdout", SimpleNamespace(buffer=output))
    monkeypatch.setattr(worker.os, "umask", lambda _mode: 0o022)
    monkeypatch.setattr(worker, "_apply_resource_limits", fail)
    monkeypatch.setattr(worker, "_materialize", lambda _request: pytest.fail("materialization started"))

    assert worker.main() == 0
    response = OCIWorkerResponse.from_json_bytes(output.getvalue())
    assert response.schema == OCI_WORKER_RESPONSE_SCHEMA
    assert response.error_category == category
    assert response.failure_stage == stage
    assert response.failure_errno == expected_errno
    assert b"private" not in output.getvalue()


@pytest.mark.parametrize("failure_boundary", ["publication", "producer-teardown", "packed-read", "artifact-write"])
def test_real_store_publication_and_producer_teardown_memoryerror_remain_coarse_store_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_boundary: str,
) -> None:
    from palimpsest_local import artifact_store

    fixture = _materialization_fixture(tmp_path)
    request = _fixture_worker_request(fixture)
    worker_scratch = tmp_path / "worker-scratch"
    worker_scratch.mkdir(mode=0o700)
    monkeypatch.chdir(worker_scratch)
    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *_args, **_kwargs: fixture.toolchain)

    captured: dict[str, object] = {}
    original_lease_layer = worker.SourceCAS.lease_layer
    original_stage_layer = worker.stage_layer
    original_verify_structure = oci_store.ArtifactStore._verify_structure

    @contextmanager
    def observed_lease_layer(source_cas, *args, **kwargs):
        with original_lease_layer(source_cas, *args, **kwargs) as source:
            captured["source_fd"] = source._file_fd
            yield source

    @contextmanager
    def observed_stage_layer(*args, **kwargs):
        with original_stage_layer(*args, **kwargs) as staged:
            captured["staged"] = staged
            captured["staged_fd"] = staged._spool.fileno()
            yield staged

    class DescriptorBackedPackedFile:
        def __init__(self, payload: bytes, *, fail_on_close: bool) -> None:
            self._file = tempfile.TemporaryFile(mode="w+b")
            self._file.write(payload)
            self._file.seek(0)
            self._fail_on_close = fail_on_close

        def fileno(self) -> int:
            return self._file.fileno()

        def seek(self, *args):
            return self._file.seek(*args)

        def read(self, *args):
            if failure_boundary == "packed-read":
                raise OSError(errno.EIO, "private-packed-read-secret")
            return self._file.read(*args)

        def close(self) -> None:
            self._file.close()
            if self._fail_on_close:
                raise MemoryError("private-teardown-secret")

    @contextmanager
    def packed_fixture(staged, **_kwargs):
        image = _minimal_squashfs()
        identity = fixture.toolchain.identity
        receipt = PackedSquashFSReceipt(
            policy_id=SQUASHFS_PACK_POLICY_ID,
            policy_fingerprint=DEFAULT_SQUASHFS_PACK_POLICY.fingerprint,
            source_ordinal=staged.receipt.ordinal,
            source_diff_id=staged.receipt.diff_id,
            normalized_tar_digest=_digest("8"),
            normalized_tar_size=staged.receipt.uncompressed_size,
            entries=staged.receipt.members,
            packer_version=identity.version,
            packer_sha256=identity.executable_digest.removeprefix("sha256:"),
            image_digest=f"sha256:{hashlib.sha256(image).hexdigest()}",
            image_size=len(image),
            structural_verifier=SQUASHFS_STRUCTURAL_VERIFIER_ID,
            toolchain_fingerprint=identity.fingerprint,
            toolchain_dependency_digests=identity.dependency_digests,
        )
        packed_file = DescriptorBackedPackedFile(image, fail_on_close=failure_boundary == "producer-teardown")
        captured["packed_fd"] = packed_file.fileno()
        packed = LeasedSquashFS(packed_file, receipt)
        captured["packed"] = packed
        try:
            yield packed
        finally:
            close_error = packed._close()
            if close_error is not None:
                raise close_error

    def fail_publication(fd: int, size: int, maximum: int) -> None:
        captured["publication_fd"] = fd
        original_verify_structure(fd, size, maximum)
        if failure_boundary == "publication":
            raise MemoryError("private-publication-secret")
        raise oci_store.ArtifactStoreError("artifact-structure", "injected publication rejection")

    monkeypatch.setattr(worker.SourceCAS, "lease_layer", observed_lease_layer)
    monkeypatch.setattr(worker, "stage_layer", observed_stage_layer)
    monkeypatch.setattr(worker, "pack_staged_squashfs", packed_fixture)
    monkeypatch.setattr(oci_store.ArtifactStore, "_verify_structure", staticmethod(fail_publication))
    if failure_boundary == "artifact-write":
        original_write_all = artifact_store._write_all

        def no_space(*args):
            raise OSError(errno.ENOSPC, "private-publication-space-secret")

        def fail_artifact_write(fd, payload):
            # Exercise the real suppressed-context ArtifactStoreError boundary.
            with monkeypatch.context() as writing:
                writing.setattr(artifact_store.os, "write", no_space)
                original_write_all(fd, payload)

        monkeypatch.setattr(artifact_store, "_write_all", fail_artifact_write)

    expected_error = SquashFSPackError if failure_boundary == "packed-read" else worker._WorkerResourceError
    if failure_boundary == "artifact-write":
        expected_error = artifact_store.ArtifactStoreError
    with pytest.raises(expected_error) as raised:
        worker._materialize(request)

    if failure_boundary == "packed-read":
        assert raised.value.code == "oci-packed-io"
        assert worker._io_errno(raised.value, raised.value.code) == errno.EIO
    elif failure_boundary == "artifact-write":
        assert raised.value.code == "artifact-write"
        assert worker._io_errno(raised.value, raised.value.code) == errno.ENOSPC
    else:
        assert raised.value.failure_stage == "store"
        assert raised.value.failure_errno is None
    observed = "store" if failure_boundary != "producer-teardown" else None
    assert worker._operation_stage(raised.value) == observed
    from palimpsest_local import hub_image_builder

    category = worker._category(raised.value)
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        category,
        failure_code=worker._failure_code(raised.value, category),
        operation_stage=observed,
        io_errno=worker._io_errno(raised.value, worker._failure_code(raised.value, category)),
    )
    decoded = OCIWorkerResponse.from_json_bytes(response.to_json_bytes())
    parent_error = OCIHardWorkerError(
        "oci-worker-" + category,
        "fixed failure",
        failure_code=decoded.failure_code,
        operation_stage=decoded.operation_stage,
        io_errno=decoded.io_errno,
    )
    assert json.loads(hub_image_builder._failure_summary(parent_error, "execution"))["stage"] == (
        "derived_store" if observed == "store" else "materialization"
    )
    if failure_boundary == "artifact-write":
        facts = json.loads(hub_image_builder._failure_summary(parent_error, "execution"))
        assert facts["code"] == "artifact-write" and facts["io_errno"] == errno.ENOSPC
    assert "private" not in str(raised.value)
    assert captured["staged"]._closed
    assert captured["packed"]._closed
    for name in ("source_fd", "staged_fd", "packed_fd", "publication_fd"):
        if name not in captured:
            continue
        with pytest.raises(OSError):
            os.fstat(captured[name])

    monkeypatch.setattr(oci_store.ArtifactStore, "_verify_structure", staticmethod(original_verify_structure))
    with fixture.store._authority() as authority:
        assert fixture.store._record_from_index(authority, request.key) is None
    with pytest.raises(oci_store.ArtifactStoreError) as unpublished:
        fixture.store._artifacts.verify_squashfs(
            captured["packed"].receipt.image_digest,
            captured["packed"].receipt.image_size,
            maximum=oci_store.MAX_OCI_STORE_IMAGE_BYTES,
        )
    assert unpublished.value.code == "artifact-missing"


@pytest.mark.parametrize(
    ("stage", "number", "fragment"),
    [
        ("packer-dependency-inspection", errno.EAGAIN, "dependency inspection"),
        ("packer-toolchain-version", errno.ENOMEM, "toolchain version check"),
        ("packer-pinned-version", None, "pinned filesystem-packer version spawn"),
        ("packer-final-spawn", errno.EAGAIN, "final filesystem-packer spawn"),
    ],
)
def test_parent_resource_detail_uses_only_fixed_stage_and_errno_text(stage, number, fragment):
    request = _request()
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "resource",
        failure_stage=stage,
        failure_errno=number,
    )

    detail = materializer._reported_worker_resource_detail(response)

    assert fragment in detail
    assert (errno.errorcode[number] in detail) if number is not None else "no operating-system errno" in detail
    assert "RLIMIT_NPROC remains capped at 1024" in detail
    assert "no automatic retry or limit change" in detail


def test_parent_resource_detail_preserves_generic_no_details_rendering() -> None:
    request = _request()
    response = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "resource")

    detail = materializer._reported_worker_resource_detail(response)

    assert "exact limiting resource is not identified" in detail
    assert "RLIMIT_NPROC remains capped at 1024" in detail
    assert "during" not in detail


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("failure_stage", []),
        ("failure_stage", {}),
        ("failure_errno", []),
        ("failure_errno", {}),
        ("failure_code", {}),
        ("failure_code", "SECRET /private/path"),
        ("failure_code", "oci-layer-timeout"),
        ("io_errno", {}),
        ("io_errno", errno.ENOSPC),
        ("operation_stage", "SECRET /private/path"),
        ("operation_stage", {}),
    ],
)
def test_materialize_layer_hard_rejects_malformed_decoder_resource_facts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    value: object,
) -> None:
    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")
    original_decode = materializer.OCIWorkerResponse.from_json_bytes

    def exchange(request: OCIWorkerRequest, **_kwargs):
        response = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "resource")
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    def malformed_decode(payload: bytes):
        response = original_decode(payload)
        facts = {
            "failure_stage": response.failure_stage,
            "failure_errno": response.failure_errno,
            "failure_code": response.failure_code,
            "io_errno": response.io_errno,
            "operation_stage": response.operation_stage,
        }
        facts[field] = value
        return SimpleNamespace(
            nonce=response.nonce,
            request_digest=response.request_digest,
            status=response.status,
            result=response.result,
            error_category=response.error_category,
            **facts,
        )

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    monkeypatch.setattr(materializer.OCIWorkerResponse, "from_json_bytes", staticmethod(malformed_decode))
    with pytest.raises(OCIHardWorkerError) as raised:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
        )

    assert raised.value.code == "oci-worker-protocol"
    assert "/" not in str(raised.value)


def test_worker_process_cap_and_other_limits_are_not_relaxed(monkeypatch):
    calls = []
    monkeypatch.setattr(worker.resource, "getrlimit", lambda limit: (worker.resource.RLIM_INFINITY,) * 2)
    monkeypatch.setattr(worker.resource, "setrlimit", lambda limit, bounds: calls.append((limit, bounds)))
    worker._apply_resource_limits(30)
    assert (worker.resource.RLIMIT_CORE, (0, 0)) in calls
    assert (worker.resource.RLIMIT_CPU, (30, 30)) in calls
    assert (worker.resource.RLIMIT_NOFILE, (256, 256)) in calls
    assert (worker.resource.RLIMIT_FSIZE, (40 * 1024**3,) * 2) in calls
    if hasattr(worker.resource, "RLIMIT_NPROC"):
        assert (worker.resource.RLIMIT_NPROC, (1024, 1024)) in calls
    if hasattr(worker.resource, "RLIMIT_AS"):
        assert (worker.resource.RLIMIT_AS, (40 * 1024**3,) * 2) in calls


@pytest.mark.parametrize(
    ("inherited", "expected"),
    [
        ((2048, 4096), (1024, 1024)),
        ((100, 200), None),
        ((worker.resource.RLIM_INFINITY, worker.resource.RLIM_INFINITY), (1024, 1024)),
        ((worker.resource.RLIM_INFINITY, 80), (80, 80)),
        ((40, worker.resource.RLIM_INFINITY), (40, 1024)),
    ],
)
def test_worker_process_limit_preserves_lower_inherited_bounds(monkeypatch, inherited, expected):
    calls = []
    monkeypatch.setattr(worker.resource, "getrlimit", lambda _limit: inherited)
    monkeypatch.setattr(worker.resource, "setrlimit", lambda limit, bounds: calls.append((limit, bounds)))

    worker._limit(worker.resource.RLIMIT_NPROC, worker._MAX_WORKER_PROCESSES)

    assert calls == ([] if expected is None else [(worker.resource.RLIMIT_NPROC, expected)])


def test_parent_worker_boundary_caps_response_bytes(tmp_path: Path) -> None:
    request = _request()
    script = f"import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'x'*{MAX_OCI_WORKER_MESSAGE_BYTES + 1})"

    with pytest.raises(OCIHardWorkerError, match="response exceeds its bound"):
        materializer._spawn_and_exchange(
            request,
            scratch=tmp_path,
            timeout_seconds=2,
            grace_seconds=0.2,
            command=(sys.executable, "-c", script),
        )


@pytest.mark.skipif(os.name != "posix", reason="process-group signals require POSIX")
def test_parent_worker_boundary_terminates_and_reaps_timed_out_group(tmp_path: Path) -> None:
    request = _request()
    script = "import sys,time; sys.stdin.buffer.read(); time.sleep(30)"

    with pytest.raises(OCIHardWorkerError, match="wall-clock deadline") as raised:
        materializer._spawn_and_exchange(
            request,
            scratch=tmp_path,
            timeout_seconds=0.2,
            grace_seconds=0.5,
            command=(sys.executable, "-c", script),
        )

    process = raised.value.process
    assert process.poll() is not None
    with pytest.raises(ProcessLookupError):
        os.kill(process.pid, signal.SIGCONT)


def _wait_for_descendant_ready(process, pid_file: Path) -> None:
    # The PID is published after the child's TERM handler is installed. Arm the
    # boundary against that real descendant, not Python startup scheduling.
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            if pid_file.read_text(encoding="utf-8").isdecimal():
                return
        except FileNotFoundError:
            pass
        assert process.poll() is None, "worker leader exited before descendant readiness"
        time.sleep(0.01)
    raise AssertionError("worker descendant did not publish its readiness PID")


@pytest.mark.skipif(os.name != "posix", reason="process-group signals require POSIX")
def test_parent_worker_boundary_kills_a_term_ignoring_child_after_leader_exit(tmp_path: Path) -> None:
    request = _request()
    child_pid_file = tmp_path / "child.pid"
    child_script = (
        "import os,pathlib,signal,time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({os.fspath(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    leader_script = (
        "import pathlib,subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_script!r}])\n"
        "sys.stdin.buffer.read()\n"
        "time.sleep(30)\n"
    )

    with pytest.raises(OCIHardWorkerError, match="wall-clock deadline"):
        materializer._spawn_and_exchange(
            request,
            scratch=tmp_path,
            timeout_seconds=0.2,
            grace_seconds=0.5,
            command=(sys.executable, "-c", leader_script),
            register_worker=lambda process: _wait_for_descendant_ready(process, child_pid_file),
        )

    child_pid = int(child_pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, signal.SIGCONT)


@pytest.mark.skipif(os.name != "posix", reason="process-group signals require POSIX")
@pytest.mark.parametrize("rc,code", [(0, "oci-worker-protocol"), (17, "oci-worker-exit")])
def test_parent_worker_boundary_rejects_exit_with_a_live_descendant(tmp_path: Path, rc: int, code: str) -> None:
    request = _request()
    child_pid_file = tmp_path / "successful-child.pid"
    child_script = (
        "import os,pathlib,signal,time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"pathlib.Path({os.fspath(child_pid_file)!r}).write_text(str(os.getpid())); "
        "time.sleep(30)"
    )
    leader_script = (
        "import pathlib,subprocess,sys,time\n"
        f"subprocess.Popen([sys.executable, '-c', {child_script!r}])\n"
        "sys.stdin.buffer.read()\n"
        "sys.stdout.write('{}')\n"
        f"sys.exit({rc})\n"
    )

    with pytest.raises(OCIHardWorkerError, match="left a live descendant") as failed:
        materializer._spawn_and_exchange(
            request,
            scratch=tmp_path,
            timeout_seconds=30,
            grace_seconds=0.5,
            command=(sys.executable, "-c", leader_script),
            register_worker=lambda process: _wait_for_descendant_ready(process, child_pid_file),
        )

    assert failed.value.code == code
    if rc:
        assert failed.value.diagnostic.returncode == rc
    child_pid = int(child_pid_file.read_text(encoding="utf-8"))
    with pytest.raises(ProcessLookupError):
        os.kill(child_pid, signal.SIGCONT)


@pytest.mark.skipif(os.name != "posix", reason="process-group signals require POSIX")
@pytest.mark.parametrize("boundary", ["scratch", "spawn", "thread-constructor", "thread-start"])
def test_web_cancellation_reaps_worker_before_removing_scratch_at_handoff(tmp_path, monkeypatch, boundary):
    from palimpsest_local.web_job_client import cancellable_run_preparation

    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setenv("PALIMPSEST_WEB_JOB", "run")
    monkeypatch.setattr(materializer.sys, "platform", "linux")
    original_spawn = materializer.subprocess.Popen
    original_mkdtemp = materializer.tempfile.mkdtemp
    original_thread = materializer.threading.Thread
    original_start = original_thread.start
    processes = []
    scratches = []
    threads = []
    cancelled = False

    def cancel(selected):
        nonlocal cancelled
        if selected == boundary and not cancelled:
            cancelled = True
            os.kill(os.getpid(), signal.SIGUSR1)

    def mkdtemp(*args, **kwargs):
        scratch = original_mkdtemp(*args, **kwargs)
        scratches.append(Path(scratch))
        cancel("scratch")
        return scratch

    def spawn(_argv, **kwargs):
        process = original_spawn([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        processes.append(process)
        cancel("spawn")  # Before the caller has received the Popen result.
        return process

    def thread(*args, **kwargs):
        cancel("thread-constructor")
        result = original_thread(*args, **kwargs)
        threads.append(result)
        return result

    def start(selected):
        original_start(selected)
        cancel("thread-start")  # Native thread exists, before start() returns.

    monkeypatch.setattr(materializer.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(materializer.subprocess, "Popen", spawn)
    monkeypatch.setattr(materializer.threading, "Thread", thread)
    monkeypatch.setattr(original_thread, "start", start)
    try:
        with pytest.raises(SystemExit) as raised:
            with cancellable_run_preparation():
                materializer.materialize_layer_hard(
                    fixture.image,
                    0,
                    source_cas_root=fixture.source_cas_root,
                    roots=fixture.roots,
                    store=fixture.store,
                    packer_path=fixture.packer,
                    toolchain=fixture.toolchain,
                    terminate_grace_seconds=0.2,
                )
        assert raised.value.code == 128 + signal.SIGUSR1
        assert cancelled and scratches and all(not scratch.exists() for scratch in scratches)
        for process in processes:
            assert process.returncode is not None
            assert process.stdin.closed and process.stdout.closed
            with pytest.raises(ChildProcessError):
                os.waitpid(process.pid, os.WNOHANG)
        assert all(not thread.is_alive() for thread in threads)
    finally:
        for process in processes:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@pytest.mark.skipif(os.name != "posix", reason="process-group signals require POSIX")
def test_cancellation_during_failed_termination_handoff_retains_caller_worker_owner(tmp_path, monkeypatch):
    from palimpsest_local.web_job_client import cancellable_run_preparation

    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setenv("PALIMPSEST_WEB_JOB", "run")
    monkeypatch.setattr(materializer.sys, "platform", "linux")
    original_spawn = materializer.subprocess.Popen
    original_terminate = materializer._terminate_worker
    processes = []
    reaped = []

    def spawn(_argv, **kwargs):
        process = original_spawn([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        processes.append(process)
        return process

    def fail_start(thread):
        raise RuntimeError("can't start new thread")

    def interrupted_failure_handoff(self, *args, **kwargs):
        # Termination already reported failure; interrupt before the exception
        # can deliver its process field to materialize_layer_hard's except arm.
        assert kwargs["process"] is processes[0] and not kwargs["reaped"]
        os.kill(os.getpid(), signal.SIGUSR1)
        pytest.fail("failure construction continued after cancellation")

    def reap(process, scratch, scratch_fd, parent):
        # A synchronous test seam makes the retained-scratch ordering explicit;
        # the production reaper uses this same owned worker and scratch pin.
        assert process is processes[0] and process.poll() is None
        assert scratch.exists(), "scratch removed while the registered worker was still live"
        assert original_terminate(process, 0.2)
        for stream in (process.stdin, process.stdout):
            stream.close()
        materializer._cleanup_scratch(scratch, scratch_fd, parent)
        reaped.append(scratch)

    monkeypatch.setattr(materializer.subprocess, "Popen", spawn)
    monkeypatch.setattr(materializer.threading.Thread, "start", fail_start)
    monkeypatch.setattr(materializer, "_terminate_worker", lambda *args: False)
    monkeypatch.setattr(materializer._WorkerBoundaryFailure, "__init__", interrupted_failure_handoff)
    monkeypatch.setattr(materializer, "_background_reap", reap)
    try:
        with pytest.raises(SystemExit):
            with cancellable_run_preparation():
                materializer.materialize_layer_hard(
                    fixture.image,
                    0,
                    source_cas_root=fixture.source_cas_root,
                    roots=fixture.roots,
                    store=fixture.store,
                    packer_path=fixture.packer,
                    toolchain=fixture.toolchain,
                )
        assert len(reaped) == 1 and not reaped[0].exists()
        assert processes[0].returncode is not None
        with pytest.raises(ChildProcessError):
            os.waitpid(processes[0].pid, os.WNOHANG)
    finally:
        for process in processes:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()


@pytest.mark.parametrize(
    "failure,category,code,stage",
    [
        (
            worker.LayerIntakeError("oci-layer-timeout", "SECRET recipe /private/path"),
            "intake",
            "oci-layer-timeout",
            "layer_intake",
        ),
        (
            worker.LayerIntakeError("oci-expansion-limit", "SECRET expansion /private/path"),
            "intake",
            "oci-expansion-limit",
            "layer_intake",
        ),
        (
            worker.LayerIntakeError("oci-uncompressed-limit", "SECRET size /private/path"),
            "intake",
            "oci-uncompressed-limit",
            "layer_intake",
        ),
        (
            SquashFSPackError("oci-packer-timeout", "SECRET credential /private/path"),
            "pack",
            "oci-packer-timeout",
            "squashfs_packing",
        ),
        (
            oci_store.OCIStoreError("oci-store-root", "SECRET source /private/path"),
            "authority",
            "oci-store-root",
            "materialization",
        ),
        (
            SquashFSPackError(
                "oci-packer-resource", "SECRET resource", failure_stage="packer-final-spawn", failure_errno=errno.EAGAIN
            ),
            "resource",
            "oci-packer-resource",
            "squashfs_packing",
        ),
        (
            worker.LayerIntakeError("oci-spool-io", "SECRET spool /private/path"),
            "intake",
            "oci-spool-io",
            "layer_intake",
        ),
        (
            SquashFSPackError("oci-packed-io", "SECRET packed /private/path"),
            "pack",
            "oci-packed-io",
            "squashfs_packing",
        ),
        (
            oci_store.OCIStoreError("oci-store-write", "SECRET write /private/path"),
            "store",
            "oci-store-write",
            "materialization",
        ),
    ],
)
def test_worker_failure_code_survives_strict_wire_parent_and_private_executor_summary(
    tmp_path, monkeypatch, failure, category, code, stage
):
    from palimpsest_local import hub_image_builder

    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")
    expected_io = {
        "oci-spool-io": errno.ENOSPC,
        "oci-packed-io": errno.EIO,
        "oci-store-write": errno.EDQUOT,
    }.get(code)
    if expected_io is not None:
        failure.__context__ = OSError(expected_io, "SECRET underlying I/O /private/path")
        failure.__suppress_context__ = True

    def fail(_request):
        raise failure

    def exchange(request, **_kwargs):
        output = io.BytesIO()
        with monkeypatch.context() as child:
            child.setattr(worker.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(request.to_json_bytes())))
            child.setattr(worker.sys, "stdout", SimpleNamespace(buffer=output))
            child.setattr(worker.os, "umask", lambda _mode: 0o022)
            child.setattr(worker, "_apply_resource_limits", lambda _seconds: None)
            child.setattr(worker, "_materialize", fail)
            assert worker.main() == 0
        payload = output.getvalue()
        response = OCIWorkerResponse.from_json_bytes(payload)
        assert response.failure_code == code and response.error_category == category
        assert response.io_errno == expected_io
        assert b"SECRET" not in payload and b"/private/path" not in payload
        return payload, 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError) as raised:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
        )
    assert raised.value.code == "oci-worker-" + category
    assert raised.value.failure_code == code
    assert raised.value.io_errno == expected_io
    summary = hub_image_builder._failure_summary(raised.value, "execution")
    facts = json.loads(summary)
    # Injecting _materialize itself does not establish an actual operation phase.
    assert facts["code"] == code and facts["stage"] == "materialization"
    assert facts["category"] == "OCIHardWorkerError"
    if category == "resource":
        assert facts["errno"] == errno.EAGAIN
        assert facts["failure_stage"] == "packer-final-spawn"
    else:
        assert facts["errno"] is None and "failure_stage" not in facts
    if expected_io is not None:
        assert facts["io_errno"] == expected_io
    else:
        assert "io_errno" not in facts
    assert "SECRET" not in summary and "/private/path" not in summary


@pytest.mark.parametrize("code", ["SECRET /private/path", "oci-layer-timeout", True, {}, [], 10])
def test_failed_response_rejects_unknown_wrong_category_and_nonstring_code(code):
    request = _request()
    value = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "pack").to_dict()
    value["failure_code"] = code
    with pytest.raises(OCIWorkerProtocolError) as raised:
        OCIWorkerResponse.from_json_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())
    assert "SECRET" not in str(raised.value) and "/private/path" not in str(raised.value)


def test_success_response_rejects_failure_code():
    request = _request()
    response = OCIWorkerResponse(request.nonce, request.digest, "succeeded", _result(request), None)
    with pytest.raises(OCIWorkerProtocolError):
        replace(response, failure_code="oci-packer-timeout")


def test_worker_failure_code_rejects_foreign_class_unknown_code_and_cycles():
    class SecretClass(Exception):
        code = "oci-packer-timeout"

    assert worker._failure_code(SecretClass("SECRET"), "pack") is None
    assert worker._failure_code(SquashFSPackError("SECRET unknown-code", "SECRET"), "pack") is None
    cause = SquashFSPackError("oci-packer-timeout", "SECRET")
    wrapper = Exception("SECRET")
    wrapper.__context__ = cause
    cause.__cause__ = wrapper
    assert worker._failure_code(wrapper, "pack") == "oci-packer-timeout"
    assert worker._failure_code(wrapper, "intake") is None


@pytest.mark.parametrize(
    "code",
    [
        "oci-prefix-layer-limit",
        "oci-prefix-timeout",
        "oci-prefix-limit",
        "oci-stage-context",
        "oci-changeset-entry-limit",
        "oci-changeset-metadata-limit",
    ],
)
def test_prefix_intake_failures_remain_typed_across_worker_protocol(code) -> None:
    failure = worker.LayerIntakeError(code, "private context")
    assert worker._category(failure) == "intake"
    request = _request()
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "intake",
        failure_code=worker._failure_code(failure, "intake"),
    )
    parsed = OCIWorkerResponse.from_json_bytes(response.to_json_bytes())
    assert parsed.failure_code == code
    assert parsed.error_category == "intake"
    assert b"private context" not in response.to_json_bytes()


@pytest.mark.parametrize("number", [True, {}, [], 0, errno.EINVAL, errno.EAGAIN, errno.ENOMEM])
def test_response_rejects_unallowlisted_io_errno(number):
    request = _request()
    value = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "intake",
        failure_code="oci-spool-io",
    ).to_dict()
    value["io_errno"] = number
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


@pytest.mark.parametrize(
    "category,code",
    [("intake", "oci-layer-timeout"), ("pack", "oci-spool-io"), ("internal", None)],
)
def test_response_rejects_io_errno_without_matching_io_code_and_category(category, code):
    request = _request()
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse(
            request.nonce,
            request.digest,
            "failed",
            None,
            category,
            failure_code=code,
            io_errno=errno.ENOSPC,
        )


@pytest.mark.parametrize(
    "number",
    [errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS, errno.EACCES, errno.EPERM, errno.EMFILE, errno.ENFILE],
)
def test_io_errno_preserves_only_observed_allowlisted_facts(number):
    failure = worker.LayerIntakeError("oci-spool-io", "SECRET")
    failure.__context__ = OSError(number, "SECRET /private/path")
    failure.__context__.__cause__ = failure
    assert worker._io_errno(failure, "oci-spool-io") == number
    assert worker._io_errno(failure, "oci-layer-timeout") is None
    failure.__context__ = OSError(errno.EINVAL, "SECRET")
    assert worker._io_errno(failure, "oci-spool-io") is None


def test_real_pack_tar_emission_intake_failure_reports_observed_packing_operation(tmp_path, monkeypatch):
    from palimpsest_local import hub_image_builder, oci_packer

    fixture = _materialization_fixture(tmp_path)
    request = _fixture_worker_request(fixture)
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.chdir(scratch)
    # Keep real host identity for SourceCAS: spoofing global sys.platform on
    # Darwin would execute Linux openat2 syscall numbers in the pytest process.
    monkeypatch.setattr(oci_packer, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *args, **kwargs: fixture.toolchain)
    monkeypatch.setattr(oci_packer, "_discover_dependency_paths", lambda _path, **_kwargs: ())
    monkeypatch.setattr(oci_packer, "_packer_version", lambda *args: fixture.toolchain.identity.version)
    observed = []

    def fail_emission(staged, output, **kwargs):
        observed.append(staged.receipt.ordinal)
        raise worker.LayerIntakeError("oci-layer-timeout", "SECRET emission /private/path")

    monkeypatch.setattr(oci_packer.StagedLayer, "emit_overlay_tar", fail_emission)
    with pytest.raises(worker.LayerIntakeError) as raised:
        worker._materialize(request)
    assert observed == [0]
    assert worker._category(raised.value) == "intake"
    assert worker._operation_stage(raised.value) == "packing"
    response = OCIWorkerResponse(
        request.nonce,
        request.digest,
        "failed",
        None,
        "intake",
        failure_code="oci-layer-timeout",
        operation_stage=worker._operation_stage(raised.value),
    )
    decoded = OCIWorkerResponse.from_json_bytes(response.to_json_bytes())
    parent_error = OCIHardWorkerError(
        "oci-worker-intake",
        "fixed failure",
        failure_code=decoded.failure_code,
        operation_stage=decoded.operation_stage,
    )
    summary = hub_image_builder._failure_summary(parent_error, "execution")
    assert json.loads(summary)["stage"] == "squashfs_packing"
    assert "SECRET" not in summary and "/private/path" not in summary


@pytest.mark.parametrize("stage", ["SECRET /private/path", True, {}, [], 10])
def test_response_rejects_unknown_and_untyped_operation_stage(stage):
    request = _request()
    value = OCIWorkerResponse(request.nonce, request.digest, "failed", None, "intake").to_dict()
    value["operation_stage"] = stage
    with pytest.raises(OCIWorkerProtocolError):
        OCIWorkerResponse.from_json_bytes(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def test_success_response_rejects_operation_stage():
    request = _request()
    response = OCIWorkerResponse(request.nonce, request.digest, "succeeded", _result(request), None)
    with pytest.raises(OCIWorkerProtocolError):
        replace(response, operation_stage="packing")


def test_operation_marker_rejects_untrusted_attributes_and_keeps_first_observation():
    failure = worker.LayerIntakeError("oci-layer-timeout", "SECRET")
    failure._oci_operation = (object(), "packing")
    assert worker._operation_stage(failure) is None
    worker._observe_operation(failure, "staging")
    worker._observe_operation(failure, "store")
    assert worker._operation_stage(failure) == "staging"


@pytest.mark.parametrize("timeout", [150.0, 300.0])
def test_service_profile_parent_wait_and_cpu_remain_capped_by_attempt(tmp_path, monkeypatch, timeout):
    fixture = _materialization_fixture(tmp_path)
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(materializer, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(materializer, "time", SimpleNamespace(monotonic=lambda: clock.now))
    original_mkdtemp = materializer.tempfile.mkdtemp

    def setup(*args, **kwargs):
        clock.now += 30.25
        return original_mkdtemp(*args, **kwargs)

    captured = []

    def exchange(request, **kwargs):
        captured.append((request, kwargs["timeout_seconds"]))
        clock.now = timeout + 1
        response = OCIWorkerResponse(request.nonce, request.digest, "succeeded", _result(request), None)
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer.tempfile, "mkdtemp", setup)
    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError, match="late materializer response"):
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
            timeout_seconds=timeout,
            pack_profile=SquashFSPackProfile.SERVICE_IMAGE,
        )
    request, wait = captured[0]
    assert wait == timeout - 30.25 < 900
    assert request.cpu_limit_seconds == int(wait) + 1
    assert request.pack_profile is SquashFSPackProfile.SERVICE_IMAGE
    assert request.key == _fixture_worker_request(fixture, SquashFSPackProfile.SERVICE_IMAGE).key
    assert request.key.pack_policy_fingerprint == SERVICE_IMAGE_SQUASHFS_PACK_POLICY.fingerprint


@pytest.mark.parametrize("profile", list(SquashFSPackProfile))
def test_child_real_pack_boundary_selects_fixed_policy_with_slow_clock_fixture(tmp_path, monkeypatch, profile):
    from palimpsest_local import oci_packer

    fixture = _materialization_fixture(tmp_path)
    request = _fixture_worker_request(fixture, profile)
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.chdir(scratch)
    monkeypatch.setattr(oci_packer, "sys", SimpleNamespace(platform="linux"))
    selected = []

    def discover(*args, **kwargs):
        selected.append(kwargs["policy"])
        return fixture.toolchain

    monkeypatch.setattr(worker, "discover_squashfs_toolchain", discover)
    monkeypatch.setattr(oci_packer, "_discover_dependency_paths", lambda _path, **_kwargs: ())
    monkeypatch.setattr(oci_packer, "_packer_version", lambda *args: fixture.toolchain.identity.version)
    image = _minimal_squashfs()
    waits = []
    clock = SimpleNamespace(now=0.0)
    processes = []

    class SlowPacker:
        def wait(self, timeout):
            waits.append(timeout)
            clock.now += min(180.0, timeout)
            if timeout < 180:
                raise oci_packer.subprocess.TimeoutExpired("<verified-mksquashfs>", timeout)
            return 0

    def spawn(argv, **kwargs):
        # Keep the actual pinned descriptor, fixed argv, normalized tar and
        # output publication path; virtualize only the slow process clock.
        assert argv[0] == "<verified-mksquashfs>"
        assert argv[1:3] == ["-", "layer.squashfs"]
        assert argv[3 : 3 + len(oci_packer.SQUASHFS_PACKER_FIXED_ARGUMENTS)] == list(
            oci_packer.SQUASHFS_PACKER_FIXED_ARGUMENTS
        )
        assert request.source.requested_reference not in repr(argv)
        assert kwargs["executable"].endswith(str(kwargs["pass_fds"][0]))
        assert kwargs["stdin"].read(512)
        fd = os.open("layer.squashfs", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=kwargs["pass_fds"][1])
        try:
            os.write(fd, image)
        finally:
            os.close(fd)
        process = SlowPacker()
        processes.append(process)
        return process

    terminated = []
    monkeypatch.setattr(oci_packer.subprocess, "Popen", spawn)
    monkeypatch.setattr(oci_packer, "_terminate_process", lambda process, *args, **kwargs: terminated.append(process))
    if profile is SquashFSPackProfile.CANONICAL:
        with pytest.raises(SquashFSPackError, match="oci-packer-timeout"):
            worker._materialize(request)
        assert waits == [120.0] and clock.now == 120.0
        assert terminated == processes
    else:
        result = worker._materialize(request)
        assert result.receipt.key_digest == request.key.digest
        assert result.receipt.image_digest == f"sha256:{hashlib.sha256(image).hexdigest()}"
        assert waits == [900.0] and clock.now == 180.0
        assert not terminated
    assert selected == [profile.policy]
    assert not list(scratch.iterdir())


def test_worker_spawn_and_pipe_startup_do_not_reset_remaining_deadline(tmp_path, monkeypatch):
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(materializer, "time", SimpleNamespace(monotonic=lambda: clock.now))
    waits = []
    process = SimpleNamespace(
        pid=12345,
        stdin=io.BytesIO(),
        stdout=io.BytesIO(),
        returncode=0,
        wait=lambda timeout: waits.append(timeout),
    )

    def spawn(*args, **kwargs):
        clock.now += 3
        return process

    class PipeThread:
        ident = 1

        def __init__(self, **kwargs):
            pass

        def start(self):
            clock.now += 1

        def join(self, **kwargs):
            pass

    monkeypatch.setattr(materializer.subprocess, "Popen", spawn)
    monkeypatch.setattr(materializer.threading, "Thread", PipeThread)
    monkeypatch.setattr(materializer, "_group_exists", lambda pid: False)
    output, code, actual = materializer._spawn_and_exchange(
        _request(), scratch=tmp_path, timeout_seconds=10, grace_seconds=0.1
    )
    assert (output, code, actual) == (b"", 0, process)
    assert waits == [5]


@pytest.mark.parametrize(
    ("boundary", "expected_phase"),
    [("source-entry", "source"), ("stage-entry", "staging"), ("source-exit", None), ("stage-exit", None)],
)
def test_prefix_resource_entry_and_cleanup_keep_observed_operation_phase(
    tmp_path, monkeypatch, boundary, expected_phase
) -> None:
    fixture = _materialization_fixture(tmp_path, acquisition=True, repeated=True)
    request = _fixture_worker_request(fixture, ordinal=2)
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.chdir(scratch)
    original_lease = worker.SourceCAS.lease_layer
    original_stage = worker.stage_layer
    opened = []
    staged_layers = []

    @contextmanager
    def lease(cas, snapshot, ordinal):
        if ordinal == 0 and boundary == "source-entry":
            raise MemoryError("private prefix entry")
        with original_lease(cas, snapshot, ordinal) as source:
            opened.append(source._file_fd)
            yield source
        if ordinal == 0 and boundary == "source-exit":
            raise MemoryError("private prefix teardown")

    @contextmanager
    def stage(source, **kwargs):
        with original_stage(source, **kwargs) as staged:
            staged_layers.append(staged)
            if source._ordinal == 0 and boundary == "stage-entry":
                raise MemoryError("private prefix staging")
            yield staged
        if source._ordinal == 0 and boundary == "stage-exit":
            raise MemoryError("private prefix teardown")

    def forbidden(*args, **kwargs):
        pytest.fail("failed prefix reached packer or publication")

    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *args, **kwargs: fixture.toolchain)
    monkeypatch.setattr(worker.SourceCAS, "lease_layer", lease)
    monkeypatch.setattr(worker, "stage_layer", stage)
    monkeypatch.setattr(worker, "pack_staged_squashfs", forbidden)
    monkeypatch.setattr(oci_store.ArtifactStore, "publish_squashfs", forbidden)
    with pytest.raises(worker._WorkerResourceError) as raised:
        worker._materialize(request)
    assert worker._category(raised.value) == "resource"
    assert worker._operation_stage(raised.value) == expected_phase
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)
    assert all(staged._spool.closed for staged in staged_layers)
    assert not list((fixture.roots.oci_derived_store / "keys").iterdir())


def test_cumulative_prefix_deadline_interrupts_second_real_stage_before_local_timeout(tmp_path, monkeypatch):
    from functools import partial

    from palimpsest_local.oci_source import LeasedSourceLayer

    fixture = _materialization_fixture(tmp_path, acquisition=True, repeated=True)
    request = _fixture_worker_request(fixture, ordinal=2)
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir(mode=0o700)
    monkeypatch.chdir(scratch)
    clock = SimpleNamespace(now=0.0)
    timer = SimpleNamespace(monotonic=lambda: clock.now)
    original_lease = worker.SourceCAS.lease_layer
    original_chunks = LeasedSourceLayer.chunks
    streamed = []
    exhausted = []

    @contextmanager
    def lease(cas, snapshot, ordinal):
        with original_lease(cas, snapshot, ordinal) as source:
            if ordinal == 1:
                clock.now = 200.0
            yield source

    def chunks(source, *args, **kwargs):
        for chunk in original_chunks(source, *args, **kwargs):
            streamed.append(source._ordinal)
            if source._ordinal == 1:
                clock.now = 301.0
            yield chunk
        exhausted.append(source._ordinal)

    def forbidden(*args, **kwargs):
        pytest.fail("expired cumulative prefix reached packer or publication")

    monkeypatch.setattr(worker, "time", timer)
    monkeypatch.setattr(worker, "stage_layer", partial(worker.stage_layer, clock=timer.monotonic))
    monkeypatch.setattr(worker, "discover_squashfs_toolchain", lambda *args, **kwargs: fixture.toolchain)
    monkeypatch.setattr(worker.SourceCAS, "lease_layer", lease)
    monkeypatch.setattr(LeasedSourceLayer, "chunks", chunks)
    monkeypatch.setattr(worker, "pack_staged_squashfs", forbidden)
    monkeypatch.setattr(oci_store.ArtifactStore, "publish_squashfs", forbidden)
    with pytest.raises(worker.LayerIntakeError) as raised:
        worker._materialize(request)
    assert raised.value.code == "oci-prefix-timeout"
    assert worker._operation_stage(raised.value) == "staging"
    assert 0 in streamed and 1 in streamed and 2 not in streamed
    assert exhausted == [0]
    assert not list((fixture.roots.oci_derived_store / "keys").iterdir())


@contextmanager
def _vz_transport_child(code):
    process = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        yield process, vz_worker._Transport(process, time.monotonic() + 10)
    finally:
        process.wait(timeout=10)
        for stream in (process.stdin, process.stdout, process.stderr):
            stream.close()


def test_vz_real_early_exit_drains_stderr_even_when_stdout_eof_is_selected_first(monkeypatch):
    original_selector = vz_worker.selectors.DefaultSelector

    class StdoutFirstSelector(original_selector):
        def select(self, timeout=None):
            return sorted(super().select(timeout), key=lambda event: event[0].data != "stdout")

    monkeypatch.setattr(vz_worker.selectors, "DefaultSelector", StdoutFirstSelector)
    with _vz_transport_child("import os; os.write(2,b'RuntimeError: unsafe bytecode cache\\n'); os._exit(23)") as (
        process,
        transport,
    ):
        process.wait(timeout=10)
        with pytest.raises(vz_worker.VZWorkerHold) as raised:
            transport.receive()
        diagnostics = json.loads(json.dumps(raised.value.private_diagnostics()))
        assert diagnostics["returncode"] == 23
        assert base64.b64decode(diagnostics["stderr_tail_base64"]) == b"RuntimeError: unsafe bytecode cache\n"
        assert diagnostics["stderr_eof"] is True
        assert diagnostics["stderr_truncated"] is False
        assert "unsafe bytecode cache" not in str(raised.value)
        assert "unsafe bytecode cache" not in repr(raised.value)


def test_vz_real_child_private_stderr_tail_is_bounded_without_loosening_total_cap():
    size = 3 * vz_worker.MAX_PRIVATE_STDERR
    secret = b"private fatal detail\n"
    with _vz_transport_child(f"import os; os.write(2,b'x'*{size}+{secret!r}); os._exit(29)") as (_, transport):
        with pytest.raises(vz_worker.VZWorkerHold) as raised:
            transport.receive()
        diagnostics = raised.value.private_diagnostics()
        tail = base64.b64decode(diagnostics["stderr_tail_base64"])
        assert len(tail) == vz_worker.MAX_PRIVATE_STDERR
        assert tail.endswith(secret)
        assert diagnostics["stderr_bytes_observed"] == size + len(secret)
        assert diagnostics["stderr_truncated"] is True
        assert secret.decode().strip() not in str(raised.value)
    with _vz_transport_child(f"import os; os.write(2,b'x'*{vz_worker.MAX_JSON + 1}); os._exit(31)") as (_, transport):
        with pytest.raises(vz_worker.VZWorkerHold) as raised:
            transport.receive()
        diagnostics = raised.value.private_diagnostics()
        assert diagnostics["stderr_bytes_observed"] > vz_worker.MAX_JSON
        assert len(base64.b64decode(diagnostics["stderr_tail_base64"])) == vz_worker.MAX_PRIVATE_STDERR


@pytest.mark.parametrize("operation", ["receive", "finish"])
def test_vz_real_child_frame_and_exit_errors_expose_private_evidence(operation):
    code = "import os,struct; os.write(2,b'private child failure'); "
    if operation == "receive":
        code += f"os.write(1,struct.pack('>I',{vz_worker.MAX_JSON + 1})); "
    code += "os._exit(37)"
    with _vz_transport_child(code) as (process, transport):
        process.wait(timeout=10)
        with pytest.raises(vz_worker.VZWorkerHold) as raised:
            getattr(transport, operation)()
        diagnostics = raised.value.private_diagnostics()
        assert diagnostics["returncode"] == 37
        assert base64.b64decode(diagnostics["stderr_tail_base64"]) == b"private child failure"
        assert "private child failure" not in str(raised.value)


def test_vz_transaction_preserves_marker_and_private_child_failure_without_retry(tmp_path, monkeypatch):
    custody = tmp_path / "custody"
    custody.mkdir(mode=0o700)
    home = tmp_path / "lima"
    config_path = tmp_path / "worker.json"
    record = {
        "name": "owned-worker",
        "status": "Running",
        "arch": "aarch64",
        "vmType": "vz",
        "dir": str(home / "owned-worker"),
    }
    selected = vz_worker.VZWorker(
        {
            "custody_root": str(custody),
            "lima_home": str(home),
            "instance": {"name": "owned-worker", "arch": "aarch64", "vm_type": "vz"},
            "guest": {
                "python": "/pinned/python",
                "python_sha256": _digest("a"),
                "package_root": "/pinned/source",
                "package_fingerprint": _digest("b"),
            },
        },
        config_path,
        (),
    )
    children = []
    retained = []

    def spawn(self, arguments):
        if not children:
            code = f"import os; os.write(1,{json.dumps(record).encode()!r})"
        else:
            code = "import os; os.write(2,b'RuntimeError: unsafe bytecode cache\\n'); os._exit(41)"
        process = subprocess.Popen(
            [sys.executable, "-I", "-B", "-c", code],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        children.append(process)
        process.wait(timeout=10)
        return process

    monkeypatch.setattr(vz_worker.VZWorker, "_spawn", spawn)
    monkeypatch.setattr(vz_worker.VZWorker, "_check_instance", lambda self: None)
    monkeypatch.setattr(vz_worker, "_HELD", retained)
    monkeypatch.setattr(vz_worker, "retain_preparation_custody", lambda *resources: None)
    try:
        with pytest.raises(vz_worker.VZWorkerHold) as raised:
            with selected.transaction("prepare-test"):
                pytest.fail("dead worker reached the operation body")
        diagnostics = raised.value.private_diagnostics()
        assert diagnostics["returncode"] == 41
        assert base64.b64decode(diagnostics["stderr_tail_base64"]) == b"RuntimeError: unsafe bytecode cache\n"
        assert (custody / "active.json").is_file()
        assert len(retained) == 1
        assert len(children) == 2
        assert "unsafe bytecode cache" not in str(raised.value)
        with pytest.raises(BlockingIOError):
            with selected.transaction("prepare-test"):
                pytest.fail("retained request was replayed")
        assert len(children) == 2
    finally:
        for process in children:
            process.wait(timeout=10)
            for stream in (process.stdin, process.stdout, process.stderr):
                stream.close()
        for _, rootfd, lockfd in retained:
            os.close(lockfd)
            os.close(rootfd)


@pytest.mark.parametrize("category", sorted(OCI_WORKER_ERROR_CATEGORIES))
def test_parent_records_bound_failure_category(tmp_path, monkeypatch, category):
    from palimpsest_local.oci_worker_protocol import OCI_WORKER_CATEGORY_CODES

    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")
    nested = next(iter(sorted(OCI_WORKER_CATEGORY_CODES.get(category, ()))), None)

    def exchange(request, **kwargs):
        response = OCIWorkerResponse(
            request.nonce, request.digest, "failed", None, category, failure_code=nested, operation_stage="staging"
        )
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError) as failed:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
        )
    record = failed.value.diagnostic.record()
    assert record["error_category"] == category
    assert record["failure_code"] == nested
    assert record["code"] == (nested or "oci-worker-" + category)
    assert "operation_stage=staging" in str(failed.value)


@pytest.mark.parametrize(
    "program,category,rc",
    [
        ("os.kill(os.getpid(),9)", "signal", -9),
        ("sys.exit(17)", "exit", 17),
        ("sys.stdout.close()", "empty-response", 0),
        ('print("PRIVATE GARBAGE")', "protocol", None),
        ("time.sleep(60)", "timeout", -15),
    ],
)
def test_child_outcome_reaches_parent_error(tmp_path, monkeypatch, program, category, rc):
    fixture = _materialization_fixture(tmp_path)
    monkeypatch.setattr(materializer.sys, "platform", "linux")
    original = materializer._spawn_and_exchange

    def exchange(request, **kwargs):
        return original(
            request,
            **kwargs,
            command=(
                sys.executable,
                "-c",
                'import os,sys,time; sys.stdin.buffer.read(); print("PRIVATE STDERR", file=sys.stderr); ' + program,
            ),
        )

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    with pytest.raises(OCIHardWorkerError) as failed:
        materializer.materialize_layer_hard(
            fixture.image,
            0,
            source_cas_root=fixture.source_cas_root,
            roots=fixture.roots,
            store=fixture.store,
            packer_path=fixture.packer,
            toolchain=fixture.toolchain,
            timeout_seconds=1 if category == "timeout" else 10,
        )
    record = failed.value.diagnostic.record()
    assert record["code"] == "oci-worker-" + category
    assert record["returncode"] == rc
    assert "PRIVATE" not in str(failed.value)


def test_rejection_history_bounds_and_read_only(tmp_path):
    from palimpsest_local.errors import PalimpsestError
    from palimpsest_local.oci_rejection import Diagnostic, recent_rejections, record_rejection

    assert recent_rejections(tmp_path / "absent") == []
    assert not list(tmp_path.iterdir())
    for i in range(1, 36):
        assert record_rejection(tmp_path, Diagnostic("exit", returncode=i))
    assert [r["returncode"] for r in recent_rejections(tmp_path)] == list(range(35, 3, -1))
    (file,) = tmp_path.iterdir()
    assert file.stat().st_mode & 0o777 == 0o600
    file.write_text('[{"error_category":"PRIVATE"}]')
    with pytest.raises(PalimpsestError, match="history unavailable"):
        recent_rejections(tmp_path)
    file.unlink()
    file.symlink_to(tmp_path / "absent")
    assert not record_rejection(tmp_path, Diagnostic("timeout"))


@pytest.mark.parametrize("as_json", [False, True])
def test_public_rejection_cli(tmp_path, monkeypatch, capsys, as_json):
    from palimpsest_local import cli
    from palimpsest_local.oci_rejection import recent_rejections

    def reject(args):
        args.rejection_directory = tmp_path
        raise OCIHardWorkerError(
            "oci-worker-resource",
            "resource limit",
            failure_code="oci-packer-resource",
            operation_stage="packing",
            failure_stage="packing",
            failure_errno=errno.ENOMEM,
        )

    monkeypatch.setattr(cli, "dispatch_args", reject)
    assert cli.main(["run", *(["--json-errors"] if as_json else []), "ubuntu"]) == 1
    out, err = capsys.readouterr()
    assert not out
    (row,) = recent_rejections(tmp_path)
    if as_json:
        assert json.loads(err) == {"recorded": True, "version": 1, "rejection": row}
    else:
        assert "failure_code=oci-packer-resource" in err
    assert row["failure_stage"] == row["operation_stage"] == "packing"
    assert row["failure_errno"] == errno.ENOMEM


def test_public_preworker_request_and_read_only_summary(tmp_path, monkeypatch, capsys):
    from palimpsest_local import cli

    monkeypatch.setenv("PALIMPSEST_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "cfg"))
    monkeypatch.setattr(cli.host_journal, "_root", lambda: (None, False, False))
    archive = tmp_path / "PRIVATE.oci.tar"
    archive.touch()
    assert cli.main(["run", "--json-errors", "--name", "probe", "--layer", "bad", str(archive)]) == 1
    err = capsys.readouterr().err
    assert "PRIVATE" not in err
    failure = json.loads(err)
    assert failure["recorded"] and failure["rejection"]["code"] == "pre-worker-request"
    monkeypatch.setattr(cli.host_journal, "begin", lambda *a: pytest.fail("read wrote journal"))
    assert cli.main(["oci", "rejections"]) == 0
    assert json.loads(capsys.readouterr().out) == {"version": 1, "rejections": [failure["rejection"]]}


def test_history_preserves_io_fact_and_rejects_fabricated_values(tmp_path):
    from palimpsest_local.oci_rejection import Diagnostic, recent_rejections, record_rejection

    fact = Diagnostic("intake", "oci-spool-io", "staging", io_errno=errno.ENOSPC)
    assert record_rejection(tmp_path, fact)
    assert recent_rejections(tmp_path)[0]["io_errno"] == errno.ENOSPC
    for rc in (-128, 256, False, "9"):
        with pytest.raises(ValueError):
            Diagnostic("exit", returncode=rc)


@pytest.mark.parametrize("category", ["pre-worker-host", "pre-worker-image", "pre-worker-source"])
def test_preworker_os_error_is_bounded(category):
    from palimpsest_local.errors import PalimpsestError
    from palimpsest_local.oci_rejection import rejection_phase

    with pytest.raises(PalimpsestError) as failed, rejection_phase(category):
        raise FileNotFoundError("PRIVATE path")
    assert failed.value.diagnostic.record()["code"] == category
    assert "PRIVATE" not in str(failed.value)


def test_rejection_storage_refuses_ancestor_symlink(tmp_path):
    from palimpsest_local.errors import PalimpsestError
    from palimpsest_local.oci_rejection import Diagnostic, recent_rejections, record_rejection

    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    alias = tmp_path / "alias"
    alias.symlink_to(target, target_is_directory=True)
    assert not record_rejection(alias / "diagnostics", Diagnostic("pre-worker-host"))
    assert not list(target.iterdir())
    with pytest.raises(PalimpsestError, match="history unavailable"):
        recent_rejections(alias / "diagnostics")


def test_public_run_preserves_bound_nonresource_worker_code(tmp_path, monkeypatch, capsys):
    from palimpsest_local import cli, hub_image_builder, oci_run_adapter

    fixture = _materialization_fixture(tmp_path, process_config={"Cmd": ["/bin/true"]})
    monkeypatch.setattr(cli, "resolve_roots", lambda: fixture.roots)
    monkeypatch.setattr(cli.host_journal, "_root", lambda: (None, False, False))
    monkeypatch.setattr(
        oci_run_adapter.OCIHostConfig, "from_environment", lambda: SimpleNamespace(packer=fixture.packer)
    )
    monkeypatch.setattr(oci_run_adapter, "preflight_oci_host", lambda *a: None)
    monkeypatch.setattr(oci_run_adapter, "discover_squashfs_toolchain", lambda *a, **kw: fixture.toolchain)
    monkeypatch.setattr(
        oci_run_adapter.platforms, "resolve_domain_profile", lambda *a: SimpleNamespace(uri="qemu:///system")
    )
    monkeypatch.setattr(oci_run_adapter, "connect_oci_root_libvirt", lambda *a: pytest.fail("VM boundary reached"))

    def exchange(request, **_kwargs):
        response = OCIWorkerResponse(
            request.nonce,
            request.digest,
            "failed",
            None,
            "intake",
            failure_code="oci-spool-io",
            io_errno=errno.ENOSPC,
            operation_stage="staging",
        )
        return response.to_json_bytes(), 0, SimpleNamespace(poll=lambda: 0)

    monkeypatch.setattr(materializer, "_spawn_and_exchange", exchange)
    # Exercise the actual snapshot on its native OS: do not spoof Linux openat2 on Darwin.
    if sys.platform != "linux":
        pytest.skip("full KVM intake-to-worker path requires Linux, no VM or KVM device used")
    assert (
        cli.main(["run", "--json-errors", "--name", "probe", "--runtime-kind", "oci-root", str(tmp_path / "layout")])
        == 1
    )
    out, err = capsys.readouterr()
    assert not out
    event = json.loads(err)
    assert event["recorded"] and event["rejection"]["code"] == "oci-spool-io"
    assert not (fixture.roots.runs / "probe").exists()
    assert cli.main(["oci", "rejections"]) == 0
    assert json.loads(capsys.readouterr().out)["rejections"] == [event["rejection"]]
    error = OCIHardWorkerError(
        "oci-worker-intake", "PRIVATE", failure_code="oci-spool-io", io_errno=errno.ENOSPC, operation_stage="staging"
    )
    assert json.loads(hub_image_builder._failure_summary(error, "execution"))["worker"] == event["rejection"]
