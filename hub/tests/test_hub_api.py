"""Palimpsest Hub API, blob store, OCI bundle, and upload-offset regression tests."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import logging
import os
import tarfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from fastapi import HTTPException, Response, UploadFile
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from palimpsest_hub import cache as hub_cache
from palimpsest_hub import database as hub_database
from palimpsest_hub import main as hub_main
from palimpsest_hub.api import hub as hub_api
from palimpsest_hub.api.hub import (
    HubLayerMeta,
    HubUploadStartRequest,
    finalize_upload,
    start_upload,
)
from palimpsest_hub.main import app
from palimpsest_hub.models import (
    Base,
    PalimpsestHubLayer,
    PalimpsestHubLayerAccess,
    PalimpsestHubUpload,
)
from palimpsest_hub.services import hub_store
from palimpsest_hub.services.blob_references import blob_referenced
from palimpsest_hub.services.digest import compute_config_digest
from palimpsest_hub.services.hub_bundle import (
    ANNOTATION_CONFIG_DIGEST,
    BundleError,
    BundleLayer,
    BundleLimitError,
    ParsedBundle,
    _scan_members,
    build_manifest,
    extract_blob,
    iter_bundle_tar,
    materialize_plain_tar,
    parse_bundle,
)
from palimpsest_hub.services.hub_store import (
    KIND_BUILDKIT_CACHE,
    MEDIA_TYPE_BUILDKIT_CACHE,
    MEDIA_TYPE_IMAGE_QCOW2,
    MEDIA_TYPE_LAYER_SQUASHFS,
    HubDigestMismatch,
    HubStoreError,
    LocalPathBlobStore,
    write_upload_stream,
)


def _sha256(payload: bytes) -> str:
    return "sha256:" + hashlib.sha256(payload).hexdigest()


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalPathBlobStore:
    monkeypatch.setattr(
        hub_api,
        "get_settings",
        lambda: SimpleNamespace(
            palimpsest_hub_max_blob_bytes=1024 * 1024,
            palimpsest_hub_max_bundle_expanded_bytes=1024 * 1024,
        ),
    )
    return LocalPathBlobStore(tmp_path / "hub")


@pytest.fixture(autouse=True)
def storage_contract_writer(monkeypatch: pytest.MonkeyPatch):
    """Tokenless synthetic storage actors; original-subject revalidation is covered in test_auth/test_image_jobs."""
    from palimpsest_hub.services import image_jobs

    async def unchanged(token_info):
        return token_info

    monkeypatch.setattr(image_jobs, "fresh_writer", unchanged)


def _put_blob(store: LocalPathBlobStore, payload: bytes) -> str:
    session_id = "a" * 32
    store.start_upload(session_id)
    with store.upload_path(session_id).open("wb") as handle:
        handle.write(payload)
    finalized = store.finalize_upload(session_id, None)
    store.abort_upload(session_id)
    return finalized.blob_digest


# ---------------------------------------------------------------------------
# 1. Blob Store Invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_digest", ["../escape", "sha256:nothex", "sha256:123", "sha256:" + "g" * 64])
def test_blob_path_rejects_traversal_and_malformed_digest(store: LocalPathBlobStore, bad_digest: str):
    with pytest.raises(HubStoreError):
        store.blob_path(bad_digest)


@pytest.mark.parametrize("bad_session", ["../escape", "gg" * 16, "short", "a" * 33])
def test_upload_path_rejects_malformed_session_id(store: LocalPathBlobStore, bad_session: str):
    with pytest.raises(HubStoreError):
        store.upload_path(bad_session)


def test_upload_finalize_places_blob_at_content_addressed_path(store: LocalPathBlobStore):
    payload = b"palimpsest layer bytes"
    digest = _put_blob(store, payload)
    expected = store.root / "blobs" / "sha256" / digest[len("sha256:") :]
    assert expected.is_file()
    assert expected.read_bytes() == payload


def test_blob_promotion_does_not_report_success_without_durable_directory(store: LocalPathBlobStore, monkeypatch):
    session_id = "a" * 32
    payload = b"layer awaiting a durable directory entry"
    store.start_upload(session_id)
    store.upload_path(session_id).write_bytes(payload)

    def failed_sync():
        raise OSError("blob directory fsync failed")

    monkeypatch.setattr(store, "_sync_blob_dir", failed_sync)
    with pytest.raises(OSError, match="fsync failed"):
        store.finalize_upload(session_id, _sha256(payload))
    assert store.upload_path(session_id).read_bytes() == payload


def test_finalize_rejects_declared_digest_mismatch_and_discards_bytes(store: LocalPathBlobStore):
    session_id = "a" * 32
    store.start_upload(session_id)
    with store.upload_path(session_id).open("wb") as handle:
        handle.write(b"actual payload")
    wrong_digest = "sha256:" + "b" * 64
    with pytest.raises(HubDigestMismatch):
        store.finalize_upload(session_id, wrong_digest)
    assert not store.upload_path(session_id).exists()
    assert not (store.root / "blobs" / "sha256" / ("b" * 64)).exists()


def test_finalize_is_idempotent_for_identical_content(store: LocalPathBlobStore):
    payload = b"same content"
    first = _put_blob(store, payload)
    second = _put_blob(store, payload)
    assert first == second
    assert store.exists(first)
    assert store.size(first) == len(payload)


def test_iter_blob_supports_range_reads(store: LocalPathBlobStore):
    payload = bytes(range(256)) * 8
    digest = _put_blob(store, payload)

    full = b"".join(store.iter_blob(digest))
    assert full == payload

    middle = b"".join(store.iter_blob(digest, start=100, length=50))
    assert middle == payload[100:150]


@pytest.mark.asyncio
async def test_blob_response_returns_suffix_bytes_and_rejects_empty_suffix(store: LocalPathBlobStore):
    payload = bytes(range(100))
    digest = _put_blob(store, payload)
    response = hub_api._blob_response(
        store=store,
        digest=digest,
        total=len(payload),
        media_type="application/octet-stream",
        filename="layer.sqsh",
        range_header="bytes=-25",
    )
    assert response.status_code == 206
    assert response.headers["content-range"] == "bytes 75-99/100"
    assert b"".join([chunk async for chunk in response.body_iterator]) == payload[-25:]
    with pytest.raises(HTTPException) as denied:
        hub_api._blob_response(
            store=store,
            digest=digest,
            total=len(payload),
            media_type="application/octet-stream",
            filename="layer.sqsh",
            range_header="bytes=-0",
        )
    assert denied.value.status_code == 416


@pytest.mark.asyncio
async def test_write_upload_stream_aborts_when_exceeding_limit(store: LocalPathBlobStore):
    session_id = "e" * 32
    store.start_upload(session_id)

    async def _oversized_stream():
        yield b"x" * (1024 * 1024)

    with pytest.raises(HubStoreError, match="상한을 초과"):
        await write_upload_stream(store, session_id, _oversized_stream(), already_received=0, max_bytes=100)
    assert not store.upload_path(session_id).exists()


# ---------------------------------------------------------------------------
# 2. OCI Bundle Invariants
# ---------------------------------------------------------------------------


def _chain(store: LocalPathBlobStore, *, leaf_media_type: str = MEDIA_TYPE_LAYER_SQUASHFS) -> list[BundleLayer]:
    root_bytes = b"root layer"
    child_bytes = b"child layer"
    leaf_bytes = b"leaf layer"

    root_digest = _put_blob(store, root_bytes)
    child_digest = _put_blob(store, child_bytes)
    leaf_digest = _put_blob(store, leaf_bytes)

    return [
        BundleLayer(blob_digest=root_digest, size_bytes=len(root_bytes), name="root", config={"name": "root"}),
        BundleLayer(
            blob_digest=child_digest,
            size_bytes=len(child_bytes),
            name="child",
            config={"name": "child", "parent_digest": root_digest},
        ),
        BundleLayer(
            blob_digest=leaf_digest,
            size_bytes=len(leaf_bytes),
            name="leaf",
            config={"name": "leaf", "parent_digest": child_digest},
            media_type=leaf_media_type,
        ),
    ]


def test_bundle_is_a_valid_oci_image_layout(store: LocalPathBlobStore):
    chain = _chain(store)
    chunks = iter_bundle_tar(store, [chain])

    raw = b"".join(chunks)
    with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
        members = {member.name for member in tf.getmembers()}

    assert "oci-layout" in members
    assert "index.json" in members
    assert all(name.startswith("blobs/sha256/") for name in members if name not in {"oci-layout", "index.json"})


def test_bundle_round_trips_through_parse(store: LocalPathBlobStore, tmp_path: Path):
    chain = _chain(store)
    bundle_path = tmp_path / "bundle.tar"
    with bundle_path.open("wb") as out:
        for chunk in iter_bundle_tar(store, [chain]):
            out.write(chunk)

    parsed = parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)
    leaf = chain[-1]
    staged = tmp_path / "staged.sqsh"

    extract_blob(bundle_path, parsed.blob_members[leaf.blob_digest], staged, max_blob_bytes=1024 * 1024)
    assert _sha256(staged.read_bytes()) == leaf.blob_digest


def test_parse_bundle_reconstructs_parent_chain_from_manifest_order(store: LocalPathBlobStore, tmp_path: Path):
    chain = _chain(store)
    bundle_path = tmp_path / "bundle.tar"
    with bundle_path.open("wb") as out:
        for chunk in iter_bundle_tar(store, [chain]):
            out.write(chunk)

    parsed = parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)
    parents = [entry["parent_digest"] for entry in parsed.layers]
    assert parents == [None, chain[0].blob_digest, chain[1].blob_digest]


def test_parse_bundle_attaches_each_layer_annotated_config(store: LocalPathBlobStore, tmp_path: Path):
    chain = _chain(store)
    bundle_path = tmp_path / "bundle.tar"
    bundle_path.write_bytes(b"".join(iter_bundle_tar(store, [chain])))

    parsed = parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)

    assert [entry["config"] for entry in parsed.layers] == [layer.config for layer in chain]


def test_parse_bundle_rejects_annotated_config_parent_that_contradicts_manifest_order(
    store: LocalPathBlobStore, tmp_path: Path
):
    chain = _chain(store)
    child = chain[1]
    chain[1] = BundleLayer(
        blob_digest=child.blob_digest,
        size_bytes=child.size_bytes,
        name=child.name,
        config={**child.config, "parent_digest": chain[-1].blob_digest},
    )
    bundle_path = tmp_path / "contradictory.tar"
    bundle_path.write_bytes(b"".join(iter_bundle_tar(store, [chain])))

    with pytest.raises(BundleError, match="parent_digest.*manifest"):
        parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)


def test_parse_bundle_rejects_leaf_config_that_disagrees_with_annotation(tmp_path: Path):
    payload = b"layer bytes"
    annotated = b'{"name":"annotated"}'
    leaf = b'{"name":"manifest"}'
    manifest = {
        "layers": [
            {
                "digest": _sha256(payload),
                "size": len(payload),
                "annotations": {ANNOTATION_CONFIG_DIGEST: _sha256(annotated)},
            }
        ],
        "config": {"digest": _sha256(leaf), "size": len(leaf)},
    }
    manifest_bytes = json.dumps(manifest).encode()
    index_bytes = json.dumps({"manifests": [{"digest": _sha256(manifest_bytes), "size": len(manifest_bytes)}]}).encode()
    bundle_path = tmp_path / "contradictory-leaf.tar"
    with tarfile.open(bundle_path, mode="w") as archive:
        for name, data in (
            ("index.json", index_bytes),
            (f"blobs/sha256/{_sha256(manifest_bytes)[7:]}", manifest_bytes),
            (f"blobs/sha256/{_sha256(annotated)[7:]}", annotated),
            (f"blobs/sha256/{_sha256(leaf)[7:]}", leaf),
            (f"blobs/sha256/{_sha256(payload)[7:]}", payload),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))

    with pytest.raises(BundleError, match="leaf config.*모순"):
        parse_bundle(bundle_path, max_blob_bytes=1024, max_expanded_bytes=32 * 1024)


def test_parse_bundle_deduplicates_consistent_shared_parent(store: LocalPathBlobStore, tmp_path: Path):
    chain = _chain(store)
    bundle_path = tmp_path / "shared-parent.tar"
    bundle_path.write_bytes(b"".join(iter_bundle_tar(store, [chain, chain[:2]])))

    parsed = parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)

    assert [entry["blob_digest"] for entry in parsed.layers] == [layer.blob_digest for layer in chain]


@pytest.mark.parametrize("conflict", ["media_type", "config"])
def test_parse_bundle_rejects_conflicting_descriptors_for_shared_blob(
    store: LocalPathBlobStore, tmp_path: Path, conflict: str
):
    chain = _chain(store)
    root = chain[0]
    duplicate = BundleLayer(
        blob_digest=root.blob_digest,
        size_bytes=root.size_bytes,
        name=root.name,
        config={"name": "different"} if conflict == "config" else root.config,
        media_type=MEDIA_TYPE_IMAGE_QCOW2 if conflict == "media_type" else root.media_type,
    )
    bundle_path = tmp_path / "contradictory-shared-blob.tar"
    bundle_path.write_bytes(b"".join(iter_bundle_tar(store, [chain, [duplicate]])))

    with pytest.raises(BundleError, match="모순"):
        parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)


@pytest.mark.asyncio
async def test_bundle_digest_mismatch_rejects_before_cas_publication(
    store: LocalPathBlobStore, monkeypatch: pytest.MonkeyPatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hub_api, "get_session_factory", lambda: factory)
    monkeypatch.setattr(hub_api, "get_blob_store", lambda: store)
    payload = b"existing downloadable layer"
    monkeypatch.setattr(
        hub_api,
        "get_settings",
        lambda: SimpleNamespace(
            palimpsest_hub_max_blob_bytes=1024 * 1024, palimpsest_hub_max_bundle_expanded_bytes=1024 * 1024
        ),
    )
    existing_digest = _put_blob(store, payload)
    declared = "sha256:" + "b" * 64
    member = f"blobs/sha256/{declared[7:]}"
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w") as archive:
        info = tarfile.TarInfo(member)
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))
    monkeypatch.setattr(
        hub_api,
        "parse_bundle",
        lambda _, **__: ParsedBundle(
            layers=[{"blob_digest": declared, "size_bytes": len(payload)}], blob_members={declared: member}
        ),
    )
    try:
        with pytest.raises(HTTPException) as rejected:
            await hub_api.import_bundle(UploadFile(file=io.BytesIO(raw.getvalue())), {"project_id": "alpha"})
        assert rejected.value.status_code == 422
        assert b"".join(store.iter_blob(existing_digest)) == payload
        assert not store.exists(declared)
    finally:
        await engine.dispose()


def _write_single_layer_bundle(
    bundle_path: Path,
    payload: bytes,
    *,
    descriptor_size: int | None = None,
    layer_media_type: str | None = None,
) -> str:
    digest = _sha256(payload)
    config = b'{"name":"layer"}'
    config_digest = _sha256(config)
    layer = {"digest": digest, "size": len(payload) if descriptor_size is None else descriptor_size}
    if layer_media_type is not None:
        layer["mediaType"] = layer_media_type
    manifest = {
        "schemaVersion": 2,
        "config": {"digest": config_digest, "size": len(config)},
        "layers": [layer],
    }
    manifest_bytes = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    manifest_digest = _sha256(manifest_bytes)
    index_bytes = json.dumps(
        {"manifests": [{"digest": manifest_digest, "size": len(manifest_bytes)}]},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    with tarfile.open(bundle_path, mode="w:gz") as archive:
        for name, value in (
            ("index.json", index_bytes),
            (f"blobs/sha256/{manifest_digest[7:]}", manifest_bytes),
            (f"blobs/sha256/{config_digest[7:]}", config),
            (f"blobs/sha256/{digest[7:]}", payload),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(value)
            archive.addfile(info, io.BytesIO(value))
    return digest


def test_bundle_streaming_parser_rejects_4097th_member_without_getmembers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    compressed = tmp_path / "too-many.tar.gz"
    with tarfile.open(compressed, mode="w:gz") as archive:
        for index in range(4097):
            info = tarfile.TarInfo(f"entries/{index}")
            info.size = 0
            archive.addfile(info)
    bundle_path = materialize_plain_tar(compressed, tmp_path / "too-many.tar", max_expanded_bytes=4 * 1024 * 1024)
    monkeypatch.setattr(tarfile.TarFile, "getmembers", lambda _: (_ for _ in ()).throw(AssertionError("unbounded")))
    with pytest.raises(BundleLimitError, match="4096"):
        parse_bundle(bundle_path, max_blob_bytes=1024, max_expanded_bytes=4 * 1024 * 1024)


def test_compressed_bundle_blob_limit_and_descriptor_mismatch_leave_no_staging(tmp_path: Path):
    oversized = tmp_path / "oversized.tar.gz"
    _write_single_layer_bundle(oversized, b"\0" * 1024)
    oversized_plain = materialize_plain_tar(oversized, tmp_path / "oversized.tar", max_expanded_bytes=32 * 1024)
    with pytest.raises(BundleLimitError):
        parse_bundle(oversized_plain, max_blob_bytes=128, max_expanded_bytes=32 * 1024)

    mismatched = tmp_path / "mismatched.tar.gz"
    _write_single_layer_bundle(mismatched, b"payload", descriptor_size=8)
    mismatched_plain = materialize_plain_tar(mismatched, tmp_path / "mismatched.tar", max_expanded_bytes=32 * 1024)
    with pytest.raises(BundleError, match="선언 크기"):
        parse_bundle(mismatched_plain, max_blob_bytes=1024, max_expanded_bytes=32 * 1024)

    truncated = tmp_path / "truncated.tar"
    info = tarfile.TarInfo("blob")
    info.size = 16
    truncated.write_bytes(info.tobuf() + b"short")
    destination = tmp_path / "partial"
    with pytest.raises(BundleError):
        extract_blob(truncated, "blob", destination, expected_size=16, max_blob_bytes=1024)
    assert not destination.exists()


@pytest.mark.parametrize("mode", ["w:gz", "w:bz2", "w:xz"])
def test_materialize_supports_each_compressed_tar_format(tmp_path: Path, mode: str):
    compressed = tmp_path / f"bundle-{mode[-2:]}.tar"
    with tarfile.open(compressed, mode=mode) as archive:
        info = tarfile.TarInfo("payload")
        info.size = len(b"payload")
        archive.addfile(info, io.BytesIO(b"payload"))

    plain = tmp_path / "bundle.tar"
    assert materialize_plain_tar(compressed, plain, max_expanded_bytes=32 * 1024) == plain
    with tarfile.open(plain, mode="r:") as archive:
        assert archive.getnames() == ["payload"]


def test_materialize_rejects_gzip_expansion_and_removes_partial_spool(tmp_path: Path):
    compressed = tmp_path / "expands.tar.gz"
    with tarfile.open(compressed, mode="w:gz") as archive:
        info = tarfile.TarInfo("payload")
        info.size = 64 * 1024
        archive.addfile(info, io.BytesIO(b"x" * info.size))

    spool = tmp_path / "expands.tar"
    with pytest.raises(BundleLimitError):
        materialize_plain_tar(compressed, spool, max_expanded_bytes=1024)
    assert not spool.exists()


def test_physical_scan_bounds_oversized_pax_payload_before_tarfile_reads_it(tmp_path: Path):
    bundle_path = tmp_path / "oversized-pax.tar"
    payload = b"x" * (4 * 1024 * 1024 + 1)
    with tarfile.open(bundle_path, mode="w") as archive:
        info = tarfile.TarInfo("pax-header")
        info.type = tarfile.XHDTYPE
        info.size = len(payload)
        archive.addfile(info, io.BytesIO(payload))

    with pytest.raises(BundleLimitError, match="확장 멤버"):
        parse_bundle(bundle_path, max_blob_bytes=8 * 1024 * 1024, max_expanded_bytes=8 * 1024 * 1024)


def test_pax_size_override_round_trips_bounded_member(tmp_path: Path):
    payload = b"payload"
    info = tarfile.TarInfo("index.json")
    info.size = 0
    info.pax_headers = {"size": str(len(payload))}
    bundle = tmp_path / "pax-size.tar"
    bundle.write_bytes(info.tobuf(format=tarfile.PAX_FORMAT) + payload + b"\0" * (512 - len(payload)) + b"\0" * 1024)

    destination = tmp_path / "extracted"
    extract_blob(bundle, "index.json", destination, expected_size=len(payload), max_blob_bytes=1024)
    assert destination.read_bytes() == payload


def test_pax_export_size_over_eight_gib_scans_sparse_tar(tmp_path: Path):
    size = (1 << 33) + 1
    name = "blobs/sha256/" + "a" * 64
    info = tarfile.TarInfo(name)
    info.size = size
    header = info.tobuf(format=tarfile.PAX_FORMAT)
    assert header[156:157] == b"x"
    assert header[-512 + 124 : -512 + 136].strip(b"\0 ") == b"00000000000"
    bundle = tmp_path / "sparse-pax.tar"
    with bundle.open("wb") as output:
        output.write(header)
        output.seek(len(header) + size + (-size % 512))
        output.write(b"\0" * 1024)

    with pytest.raises(BundleLimitError):
        _scan_members(bundle, max_member_bytes=size - 1, max_expanded_bytes=size + 1024)
    members = _scan_members(bundle, max_member_bytes=size, max_expanded_bytes=size + 1024)
    assert members[name].size_bytes == size
    assert members[name].data_offset == len(header)


def test_parse_bundle_requires_a_materialized_multilayer_tar(store: LocalPathBlobStore, tmp_path: Path):
    chain = _chain(store)
    compressed = tmp_path / "bundle.tar.gz"
    with tarfile.open(compressed, mode="w:gz") as archive:
        for chunk in iter_bundle_tar(store, [chain]):
            archive.fileobj.write(chunk)

    with pytest.raises(BundleError):
        parse_bundle(compressed, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)
    bundle_path = materialize_plain_tar(compressed, tmp_path / "bundle.tar", max_expanded_bytes=1024 * 1024)
    parsed = parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)
    assert [layer["blob_digest"] for layer in parsed.layers] == [layer.blob_digest for layer in chain]


def test_nonregular_tar_payloads_consume_expansion_budget_and_leave_no_outputs(tmp_path: Path):
    compressed = tmp_path / "nonregular.tar.gz"
    with tarfile.open(compressed, mode="w:gz") as archive:
        for index in range(3):
            info = tarfile.TarInfo(f"directories/{index}")
            info.type = tarfile.DIRTYPE
            info.size = 512
            archive.addfile(info, io.BytesIO(b"x" * info.size))

    plain = materialize_plain_tar(compressed, tmp_path / "nonregular.tar", max_expanded_bytes=32 * 1024)
    staged = tmp_path / "staged"
    with pytest.raises(BundleLimitError):
        parse_bundle(plain, max_blob_bytes=1024, max_expanded_bytes=1024)
    assert not staged.exists()

    rejected_spool = tmp_path / "rejected.tar"
    with pytest.raises(BundleLimitError):
        materialize_plain_tar(compressed, rejected_spool, max_expanded_bytes=1024)
    assert not rejected_spool.exists()


def test_bundle_round_trip_preserves_disk_layer_media_type(store: LocalPathBlobStore, tmp_path: Path):
    chain = _chain(store, leaf_media_type=MEDIA_TYPE_IMAGE_QCOW2)
    bundle_path = tmp_path / "disk-layer.tar"
    bundle_path.write_bytes(b"".join(iter_bundle_tar(store, [chain])))

    parsed = parse_bundle(bundle_path, max_blob_bytes=1024 * 1024, max_expanded_bytes=1024 * 1024)
    assert parsed.layers[-1]["media_type"] == MEDIA_TYPE_IMAGE_QCOW2


def test_parse_bundle_defaults_and_validates_layer_media_type(tmp_path: Path):
    default_compressed = tmp_path / "default-media.tar.gz"
    _write_single_layer_bundle(default_compressed, b"payload")
    default_plain = materialize_plain_tar(
        default_compressed, tmp_path / "default-media.tar", max_expanded_bytes=32 * 1024
    )
    parsed = parse_bundle(default_plain, max_blob_bytes=1024, max_expanded_bytes=32 * 1024)
    assert parsed.layers[0]["media_type"] == MEDIA_TYPE_LAYER_SQUASHFS

    invalid_compressed = tmp_path / "invalid-media.tar.gz"
    _write_single_layer_bundle(invalid_compressed, b"payload", layer_media_type="application/octet-stream")
    invalid_plain = materialize_plain_tar(
        invalid_compressed, tmp_path / "invalid-media.tar", max_expanded_bytes=32 * 1024
    )
    with pytest.raises(BundleError, match="mediaType"):
        parse_bundle(invalid_plain, max_blob_bytes=1024, max_expanded_bytes=32 * 1024)


def test_build_manifest_rejects_empty_chain():
    with pytest.raises(BundleError):
        build_manifest([], {})


async def _import_bundle_over_http(payload: bytes):
    async def identity(request: Request):
        return {"project_id": "alpha", "user_id": "member"}

    app.dependency_overrides[hub_api._legacy_writer] = identity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            return await client.post("/v1/bundles/import", files={"file": ("bundle.tar.gz", payload)})
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_bundle_import_rejects_excess_urlencoded_fields_before_identity():
    identity_calls = []

    async def identity(request: Request):
        identity_calls.append(request)
        return {"project_id": "alpha", "user_id": "member"}

    app.dependency_overrides[hub_api._legacy_writer] = identity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/bundles/import", data={f"field-{index}": "x" for index in range(1001)})
        assert response.status_code == 400
        assert "fields" in response.json()["detail"].lower()
        assert identity_calls == []
    finally:
        app.dependency_overrides.clear()


async def _prepared_hub(tmp_path: Path, name: str, store: LocalPathBlobStore, monkeypatch: pytest.MonkeyPatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / name}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hub_api, "get_session_factory", lambda: factory)
    monkeypatch.setattr(hub_api, "get_blob_store", lambda: store)
    return engine, factory


def _gzip_bundle(store: LocalPathBlobStore, chain: list[BundleLayer]) -> bytes:
    raw = io.BytesIO()
    with gzip.GzipFile(fileobj=raw, mode="wb") as compressed:
        for chunk in iter_bundle_tar(store, [chain]):
            compressed.write(chunk)
    return raw.getvalue()


@pytest.mark.asyncio
async def test_import_rejects_conflicting_shared_descriptor_without_publishing(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    destination = LocalPathBlobStore(tmp_path / "destination")
    chain = _chain(store)
    root = chain[0]
    duplicate = BundleLayer(root.blob_digest, root.size_bytes, root.name, {"name": "different"})
    payload = b"".join(iter_bundle_tar(store, [chain, [duplicate]]))
    engine, factory = await _prepared_hub(tmp_path, "conflict.sqlite", destination, monkeypatch)
    try:
        response = await _import_bundle_over_http(payload)
        assert response.status_code == 422, response.text
        async with factory() as session:
            assert (await session.execute(select(PalimpsestHubLayer))).scalars().all() == []
        assert not destination.exists(root.blob_digest)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bundle_import_unknown_commit_outcome_retains_unregistered_cas(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Inject an unknown COMMIT outcome, not a real server-side delayed commit."""
    chain = _chain(store)
    payload = _gzip_bundle(store, chain)
    expected_bytes = {layer.blob_digest: store.blob_path(layer.blob_digest).read_bytes() for layer in chain}
    destination = LocalPathBlobStore(tmp_path / "unknown-bundle-destination")
    engine, factory = await _prepared_hub(tmp_path, "unknown-bundle-commit.sqlite", destination, monkeypatch)
    failure = OperationalError("COMMIT", {}, TimeoutError("unknown COMMIT outcome"), connection_invalidated=True)
    commit_failed = False

    async def unknown_commit(session):
        nonlocal commit_failed
        # Schema/setup is committed already; all imported descriptors must be prepared.
        rows = (await session.scalars(select(PalimpsestHubLayer))).all()
        assert {row.blob_digest for row in rows} == set(expected_bytes)
        commit_failed = True
        raise failure

    monkeypatch.setattr(AsyncSession, "commit", unknown_commit)
    try:
        response = await _import_bundle_over_http(payload)
        assert response.status_code == 500 and commit_failed
        async with factory() as session:
            # A fresh empty reference read does not prove the original COMMIT rolled back.
            for expected in expected_bytes:
                assert not await blob_referenced(session, expected)
        for expected, original in expected_bytes.items():
            retained = destination.blob_path(expected).read_bytes()
            assert retained == original and _sha256(retained) == expected
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_registers_the_whole_chain_with_its_declared_parents(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    chain = _chain(store)
    engine, factory = await _prepared_hub(tmp_path, "import.sqlite", store, monkeypatch)
    try:
        response = await _import_bundle_over_http(_gzip_bundle(store, chain))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["skipped"] == []
        assert body["imported"] == [layer.blob_digest for layer in chain]
        async with factory() as session:
            rows = {row.blob_digest: row for row in (await session.execute(select(PalimpsestHubLayer))).scalars().all()}
        assert [rows[layer.blob_digest].media_type for layer in chain] == [MEDIA_TYPE_LAYER_SQUASHFS] * 3
        assert rows[chain[-1].blob_digest].parent_digest == chain[-2].blob_digest
        assert rows[chain[0].blob_digest].parent_digest is None
        assert all(store.exists(digest) for digest in rows)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_preserves_each_config_in_a_cloud_image_parent_chain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source_store = LocalPathBlobStore(tmp_path / "source")
    destination_store = LocalPathBlobStore(tmp_path / "destination")
    base_payload = b"qcow2 base image bytes"
    runtime_payload = b"runtime squashfs bytes"
    app_payload = b"application squashfs bytes"
    base_digest = _put_blob(source_store, base_payload)
    runtime_digest = _put_blob(source_store, runtime_payload)
    app_digest = _put_blob(source_store, app_payload)
    chain_id = _sha256(b"runtime chain")
    chain = [
        BundleLayer(
            blob_digest=base_digest,
            size_bytes=len(base_payload),
            name="jammy",
            config={
                "name": "jammy",
                "kind": "cloud-image",
                "disk_format": "qcow2",
                "arch": "x86_64",
                "blob_digest": base_digest,
            },
            media_type=MEDIA_TYPE_IMAGE_QCOW2,
        ),
        BundleLayer(
            blob_digest=runtime_digest,
            size_bytes=len(runtime_payload),
            name="runtime",
            config={
                "name": "runtime",
                "blob_digest": runtime_digest,
                "parent_digest": base_digest,
                "chain_id": chain_id,
                "ubuntu_base": "24.04",
            },
        ),
        BundleLayer(
            blob_digest=app_digest,
            size_bytes=len(app_payload),
            name="application",
            config={
                "name": "application",
                "blob_digest": app_digest,
                "parent_digest": runtime_digest,
                "chain_id": chain_id,
                "python_version": "3.12",
            },
        ),
    ]
    monkeypatch.setattr(
        hub_api,
        "get_settings",
        lambda: SimpleNamespace(
            palimpsest_hub_max_blob_bytes=1024 * 1024,
            palimpsest_hub_max_bundle_expanded_bytes=1024 * 1024,
        ),
    )
    engine, factory = await _prepared_hub(tmp_path, "full-chain.sqlite", destination_store, monkeypatch)
    try:
        response = await _import_bundle_over_http(_gzip_bundle(source_store, chain))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["skipped"] == []
        assert body["imported"] == [layer.blob_digest for layer in chain]
        async with factory() as session:
            rows = {row.blob_digest: row for row in (await session.execute(select(PalimpsestHubLayer))).scalars().all()}
        assert set(rows) == {layer.blob_digest for layer in chain}
        assert all(destination_store.exists(layer.blob_digest) for layer in chain)
        assert (
            rows[base_digest].kind,
            rows[base_digest].disk_format,
            rows[base_digest].arch,
            rows[base_digest].media_type,
            rows[base_digest].parent_digest,
        ) == ("cloud-image", "qcow2", "x86_64", MEDIA_TYPE_IMAGE_QCOW2, None)
        assert (
            rows[runtime_digest].chain_id,
            rows[runtime_digest].ubuntu_base,
            rows[runtime_digest].python_version,
            rows[runtime_digest].parent_digest,
        ) == (chain_id, "24.04", None, base_digest)
        assert (
            rows[app_digest].chain_id,
            rows[app_digest].ubuntu_base,
            rows[app_digest].python_version,
            rows[app_digest].parent_digest,
        ) == (chain_id, None, "3.12", runtime_digest)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_preserves_cloud_image_descriptor_fields(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    payload = b"qcow2 base image bytes"
    digest = _put_blob(store, payload)
    base = BundleLayer(
        blob_digest=digest,
        size_bytes=len(payload),
        name="jammy",
        config={"name": "jammy", "kind": "cloud-image", "disk_format": "qcow2", "arch": "x86_64"},
        media_type=MEDIA_TYPE_IMAGE_QCOW2,
    )
    engine, factory = await _prepared_hub(tmp_path, "cloud.sqlite", store, monkeypatch)
    try:
        response = await _import_bundle_over_http(_gzip_bundle(store, [base]))
        assert response.status_code == 200, response.text
        assert response.json()["imported"] == [digest]
        async with factory() as session:
            row = (await session.execute(select(PalimpsestHubLayer))).scalar_one()
        assert (row.media_type, row.kind, row.disk_format, row.arch) == (
            MEDIA_TYPE_IMAGE_QCOW2,
            "cloud-image",
            "qcow2",
            "x86_64",
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_skips_a_descriptor_whose_media_type_contradicts_its_config(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    payload = b"mislabelled layer bytes"
    digest = _put_blob(store, payload)
    mislabelled = BundleLayer(
        blob_digest=digest,
        size_bytes=len(payload),
        name="mislabelled",
        config={"name": "mislabelled", "kind": "squashfs"},
        media_type=MEDIA_TYPE_IMAGE_QCOW2,
    )
    engine, factory = await _prepared_hub(tmp_path, "mismatch.sqlite", store, monkeypatch)
    try:
        response = await _import_bundle_over_http(_gzip_bundle(store, [mislabelled]))
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["imported"] == []
        assert [item["digest"] for item in body["skipped"]] == [digest]
        async with factory() as session:
            assert (await session.execute(select(PalimpsestHubLayer))).scalars().all() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_import_over_expansion_limit_returns_413_without_registering_anything(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    chain = _chain(store)
    payload = _gzip_bundle(store, chain)
    engine, factory = await _prepared_hub(tmp_path, "rejected.sqlite", store, monkeypatch)
    monkeypatch.setattr(
        hub_api,
        "get_settings",
        lambda: SimpleNamespace(
            palimpsest_hub_max_blob_bytes=1024 * 1024,
            palimpsest_hub_max_bundle_expanded_bytes=64,
        ),
    )
    try:
        response = await _import_bundle_over_http(payload)
        assert response.status_code == 413, response.text
        async with factory() as session:
            assert (await session.execute(select(PalimpsestHubLayer))).scalars().all() == []
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 3. Discovery & Health Routes
# ---------------------------------------------------------------------------


def test_discovery_and_health_endpoints():
    client = TestClient(app)

    root_resp = client.get("/")
    assert root_resp.status_code == 200
    root_data = root_resp.json()
    assert "versions" in root_data
    assert root_data["versions"][0]["id"] == "v1.0"

    v1_resp = client.get("/v1/")
    assert v1_resp.status_code == 200
    v1_data = v1_resp.json()
    assert "version" in v1_data
    assert v1_data["version"]["id"] == "v1.0"

    h1_resp = client.get("/v1/health")
    assert h1_resp.status_code == 200
    assert h1_resp.json() == {"status": "ok"}

    h_resp = client.get("/health")
    assert h_resp.status_code == 200
    assert h_resp.json() == {"status": "ok"}


@pytest.fixture
async def ready_dependencies(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Real SQL and store, with Redis isolated at the network boundary."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'ready.sqlite'}")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    root = tmp_path / "store"
    root.mkdir()
    settings = SimpleNamespace(palimpsest_hub_local_path=str(root))

    class Redis:
        calls = 0
        result = True

        async def ping(self):
            self.calls += 1
            return self.result

    redis = Redis()
    monkeypatch.setattr(hub_database, "_session_factory", factory)
    monkeypatch.setattr(hub_cache, "_client", redis)
    monkeypatch.setattr(hub_store, "get_settings", lambda: settings)
    monkeypatch.setattr(hub_main, "_readiness_tasks", {})
    try:
        yield SimpleNamespace(engine=engine, factory=factory, root=root, settings=settings, redis=redis)
    finally:
        await asyncio.gather(*hub_main._readiness_tasks.values(), return_exceptions=True)
        await engine.dispose()


async def _get_ready():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        return await client.get("/v1/ready")


@pytest.mark.asyncio
async def test_readiness_checks_real_sql_store_and_current_redis_ping(ready_dependencies):
    response = await _get_ready()
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "redis": "ok", "blob_store": "ok"},
    }
    assert response.headers["cache-control"] == "no-store"
    assert ready_dependencies.redis.calls == 1
    assert list(ready_dependencies.root.iterdir()) == []

    # The build-worker scaler asks every replica for this; the default response has no such field.
    app.state.build_capacity_scheduling = True
    try:
        assert (await _get_ready()).json()["build_capacity_scheduling"] is True
    finally:
        app.state.build_capacity_scheduling = False

    # An initialized Redis client is not evidence that it still answers PING.
    ready_dependencies.redis.result = False
    response = await _get_ready()
    assert response.status_code == 503
    assert response.json()["checks"]["redis"] == "error"
    ready_dependencies.redis.result = True
    assert (await _get_ready()).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["uninitialized", "query"])
async def test_readiness_database_failure_is_not_liveness_failure(ready_dependencies, monkeypatch, failure):
    if failure == "uninitialized":
        monkeypatch.setattr(hub_database, "_session_factory", None)
    else:

        @asynccontextmanager
        async def broken_session():
            async with ready_dependencies.factory() as session:

                async def execute(*args, **kwargs):
                    raise RuntimeError("secret database URL and SQL bind")

                monkeypatch.setattr(session, "execute", execute)
                yield session

        monkeypatch.setattr(hub_database, "_session_factory", broken_session)
    response = await _get_ready()
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "error", "redis": "ok", "blob_store": "ok"},
    }
    assert response.headers["cache-control"] == "no-store"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/health", "/v1/health"):
            live = await client.get(path)
            assert live.status_code == 200
            assert live.json() == {"status": "ok"}
    monkeypatch.setattr(hub_database, "_session_factory", ready_dependencies.factory)
    assert (await _get_ready()).status_code == 200


@pytest.mark.asyncio
async def test_readiness_redis_exception_is_sanitized(ready_dependencies, monkeypatch, caplog):
    async def failed_ping():
        raise RuntimeError("redis://private:secret@host")

    monkeypatch.setattr(ready_dependencies.redis, "ping", failed_ping)
    with caplog.at_level(logging.DEBUG):
        response = await _get_ready()
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "redis": "error", "blob_store": "ok"},
    }
    assert "private:secret" not in response.text + caplog.text
    # The log names the failed probe and the failure's class and Hub call site.
    assert "readiness probe failed check=redis cause=builtins.RuntimeError " in caplog.text
    assert "site=palimpsest_hub.main:_check_redis:" in caplog.text


@pytest.mark.asyncio
async def test_unhandled_request_failure_logs_class_and_hub_site_without_message(monkeypatch, caplog):
    def broken(request):
        raise RuntimeError("mysql://hub:secret-password@db/palimpsest")

    monkeypatch.setattr(hub_main, "_version_document", broken)
    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/v1/?token=query-secret")
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    # The test client's own logger prints the request URL; only Hub records count.
    hub_log = [r.getMessage() for r in caplog.records if r.name.startswith("palimpsest_hub")]
    failures = [message for message in hub_log if message.startswith("hub request failed ")]
    assert len(failures) == 1
    assert failures[0].startswith("hub request failed method=GET route=/v1/ request_id=")
    assert " cause=builtins.RuntimeError site=palimpsest_hub.main:version_discovery:" in failures[0]
    assert not any("secret" in message for message in hub_log)
    assert any(message.startswith("hub request method=GET route=/v1/ status=500 ") for message in hub_log)


def test_failure_fields_never_echo_an_untrusted_class_name_or_message():
    hostile = type("Boom\nINFO forged line", (Exception,), {})
    fields = hub_main.failure_fields(hostile("secret"))
    assert fields == "cause=unknown site=unknown"


@pytest.mark.asyncio
async def test_worker_session_pass_failure_logs_class_and_site(monkeypatch, caplog):
    from palimpsest_hub import worker as export_worker

    stop = asyncio.Event()

    async def failing_pass(settings):
        stop.set()
        raise OSError("/srv/palimpsest/hub/private-path")

    monkeypatch.setattr(export_worker, "run_session_lifecycle", failing_pass)
    with caplog.at_level(logging.DEBUG):
        await export_worker._session_lifecycle_loop(SimpleNamespace(palimpsest_hub_session_tick_seconds=0.01), stop)
    assert "Session lifecycle pass failed cause=builtins.OSError " in caplog.text
    assert "site=palimpsest_hub.worker:_session_lifecycle_loop:" in caplog.text
    assert "private-path" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["unset", "missing", "file", "child_file", "dangling_child", "denied"])
async def test_readiness_store_access_fails_without_creating_or_repairing_paths(
    ready_dependencies, monkeypatch, failure, caplog
):
    root = ready_dependencies.root
    if failure == "unset":
        ready_dependencies.settings.palimpsest_hub_local_path = ""
    elif failure == "missing":
        root.rmdir()
    elif failure == "file":
        root.rmdir()
        root.write_bytes(b"not a directory")
    elif failure == "child_file":
        (root / "uploads").write_bytes(b"not a directory")
    elif failure == "dangling_child":
        (root / "uploads").symlink_to(root / "missing-target", target_is_directory=True)
    else:
        # Mode bits are not a reliable permission-denial fixture under root.
        monkeypatch.setattr(hub_main.os, "access", lambda *args, **kwargs: False)
    response = await _get_ready()
    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "checks": {"database": "ok", "redis": "ok", "blob_store": "error"},
    }
    # The probe runs in a worker thread; its failure is still attributed.
    assert "readiness probe failed check=blob_store cause=" in caplog.text
    if failure == "denied":
        assert "cause=builtins.PermissionError site=palimpsest_hub.main:_check_blob_store_access:" in caplog.text
    if failure == "missing":
        assert not root.exists()
    elif failure == "file":
        assert root.read_bytes() == b"not a directory"
    elif failure == "child_file":
        assert (root / "uploads").read_bytes() == b"not a directory"
    elif failure == "dangling_child":
        assert (root / "uploads").is_symlink()
        assert not (root / "missing-target").exists()
    else:
        assert list(root.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("dependency", ["database", "redis", "blob_store"])
async def test_readiness_timeout_bounds_wait_and_retains_single_probe_until_recovery(
    ready_dependencies, monkeypatch, dependency, caplog
):
    monkeypatch.setattr(hub_main, "_READINESS_TIMEOUT_SECONDS", 0.01)
    release = asyncio.Event()
    thread_release = threading.Event()
    calls = 0

    if dependency == "database":

        @asynccontextmanager
        async def blocked_session():
            nonlocal calls
            calls += 1
            await release.wait()
            async with ready_dependencies.factory() as session:
                yield session

        monkeypatch.setattr(hub_database, "_session_factory", blocked_session)
    elif dependency == "redis":

        async def blocked_ping():
            nonlocal calls
            calls += 1
            await release.wait()
            return True

        monkeypatch.setattr(ready_dependencies.redis, "ping", blocked_ping)
    else:
        original_open = os.open

        def blocked_open(*args, **kwargs):
            nonlocal calls
            if args[0] == ready_dependencies.root:
                calls += 1
                thread_release.wait()
            return original_open(*args, **kwargs)

        monkeypatch.setattr(hub_main.os, "open", blocked_open)
    try:
        # A stuck dependency cannot hold the response until it finishes. No
        # elapsed-time threshold: the event stays closed throughout both calls.
        for _ in range(2):
            response = await asyncio.wait_for(_get_ready(), timeout=5)
            assert response.status_code == 503
            assert response.json()["status"] == "not_ready"
            assert response.json()["checks"][dependency] == "timeout"
            assert response.headers["cache-control"] == "no-store"
        assert calls == 1
        # Two waiting requests, one stuck probe: it is named once.
        assert caplog.text.count(f"readiness probe timed out check={dependency} ") == 1
    finally:
        release.set()
        thread_release.set()
        await asyncio.gather(*hub_main._readiness_tasks.values())
    monkeypatch.setattr(hub_main, "_READINESS_TIMEOUT_SECONDS", 2.0)
    response = await _get_ready()
    assert response.status_code == 200
    assert response.json()["checks"] == {"database": "ok", "redis": "ok", "blob_store": "ok"}


@pytest.mark.asyncio
async def test_readiness_names_each_stuck_probe_once_not_once_per_process(ready_dependencies, monkeypatch, caplog):
    monkeypatch.setattr(hub_main, "_READINESS_TIMEOUT_SECONDS", 0.01)
    for stuck in (1, 2):
        release = asyncio.Event()

        async def blocked_ping(release=release):
            await release.wait()
            return True

        monkeypatch.setattr(ready_dependencies.redis, "ping", blocked_ping)
        try:
            for _ in range(2):
                response = await asyncio.wait_for(_get_ready(), timeout=5)
                assert response.json()["checks"]["redis"] == "timeout"
            assert caplog.text.count("readiness probe timed out check=redis ") == stuck
        finally:
            release.set()
            await asyncio.gather(*hub_main._readiness_tasks.values())


@pytest.mark.asyncio
async def test_package_route_failure_log_carries_the_client_visible_request_id(monkeypatch, caplog):
    from palimpsest_hub.api import packages as package_api

    async def broken_actor():
        raise RuntimeError("keystone password secret")

    monkeypatch.setitem(app.dependency_overrides, package_api.key_actor, broken_actor)
    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/v1/auth/me")
    assert response.status_code == 500
    error = response.json()["error"]
    assert error["code"] == "INTERNAL_ERROR"
    assert error["request_id"] == response.headers["x-request-id"]
    hub_log = [r.getMessage() for r in caplog.records if r.name.startswith("palimpsest_hub")]
    failures = [message for message in hub_log if message.startswith("hub request failed ")]
    assert len(failures) == 1
    assert f" request_id={error['request_id']} cause=builtins.RuntimeError " in failures[0]
    assert "secret" not in response.text
    assert not any("secret" in message for message in hub_log)


@pytest.mark.asyncio
async def test_cancelled_readiness_request_does_not_cancel_or_duplicate_shared_work(ready_dependencies, monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def blocked_ping():
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return True

    monkeypatch.setattr(ready_dependencies.redis, "ping", blocked_ping)
    abandoned = asyncio.create_task(_get_ready())
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        monkeypatch.setattr(hub_main, "_READINESS_TIMEOUT_SECONDS", 0.01)
        # A new request still shares the original live Redis probe.
        response = await asyncio.wait_for(_get_ready(), timeout=5)
        assert response.status_code == 503
        assert response.json()["checks"]["redis"] == "timeout"
        assert calls == 1
    finally:
        release.set()
        await asyncio.gather(abandoned, return_exceptions=True)


def test_hub_log_configuration_limits_debug_to_hub_namespace(monkeypatch):
    from palimpsest_hub.logging import configure_logging

    hub_logger = logging.getLogger("palimpsest_hub")
    access_logger = logging.getLogger("uvicorn.access")
    sql_logger = logging.getLogger("sqlalchemy.engine")
    previous = (
        hub_logger.level,
        hub_logger.propagate,
        list(hub_logger.handlers),
        access_logger.disabled,
        sql_logger.level,
    )
    try:
        monkeypatch.setenv("PALIMPSEST_HUB_LOG_LEVEL", "DEBUG")
        configure_logging()
        assert hub_logger.level == logging.DEBUG
        assert hub_logger.propagate is False
        assert access_logger.disabled is True
        assert sql_logger.level == previous[4]
        monkeypatch.setenv("PALIMPSEST_HUB_LOG_LEVEL", "INFO")
        configure_logging()
        assert hub_logger.level == logging.INFO
    finally:
        hub_logger.handlers = previous[2]
        hub_logger.setLevel(previous[0])
        hub_logger.propagate = previous[1]
        access_logger.disabled = previous[3]


@pytest.mark.parametrize("level", [logging.INFO, logging.DEBUG])
def test_hub_request_logs_template_status_duration_without_secrets(level):
    from palimpsest_hub.main import logger as request_logger

    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    handler = Capture()
    old_level = request_logger.level
    request_logger.addHandler(handler)
    request_logger.setLevel(level)
    try:
        client = TestClient(app)
        response = client.get(
            "/app/hub.js?token=secret-query-value",
            headers={"X-Auth-Token": "secret-header-value"},
        )
        assert response.status_code == 200
        missing = client.get("/unmatched/secret-path-value?password=secret-query-value")
        assert missing.status_code == 404
    finally:
        request_logger.removeHandler(handler)
        request_logger.setLevel(old_level)

    lines = [record.getMessage() for record in records]
    assert any("method=GET route=/app/{asset} status=200 duration_ms=" in line for line in lines)
    assert any("method=GET route=<unmatched> status=404 duration_ms=" in line for line in lines)
    if level == logging.INFO:
        assert all(record.levelno == logging.INFO for record in records)
    else:
        assert any(
            record.levelno == logging.DEBUG and "query_present=True query_bytes_bounded=" in record.getMessage()
            for record in records
        )
    assert not any(
        secret in line
        for line in lines
        for secret in ("secret-query-value", "secret-header-value", "secret-path-value", "password", "token=")
    )


@pytest.mark.asyncio
async def test_hub_request_internal_error_does_not_log_exception_or_query():
    from palimpsest_hub.main import log_request
    from palimpsest_hub.main import logger as request_logger

    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture()
    old_level = request_logger.level
    request_logger.addHandler(handler)
    request_logger.setLevel(logging.DEBUG)

    async def fail(_request):
        raise RuntimeError("SQL bind=secret-bind-value; OpenStack token=secret-token-value")

    try:
        request = Request(
            {
                "type": "http",
                "method": "POST",
                "path": "/hidden",
                "query_string": b"key=secret-query-value",
                "headers": [],
            }
        )
        response = await log_request(request, fail)
    finally:
        request_logger.removeHandler(handler)
        request_logger.setLevel(old_level)
    assert response.status_code == 500
    assert any("route=<unmatched> status=500 duration_ms=" in record for record in records)
    assert not any("secret-" in record or "SQL bind" in record for record in records)


# ---------------------------------------------------------------------------
# 4. Schema Models & Validation
# ---------------------------------------------------------------------------


def test_cloud_image_meta_resolves_media_type_by_disk_format():
    assert HubLayerMeta(name="torch", kind="squashfs").resolved_media_type() == MEDIA_TYPE_LAYER_SQUASHFS
    assert (
        HubLayerMeta(name="ubuntu", kind="cloud-image", disk_format="qcow2", arch="x86_64").resolved_media_type()
        == MEDIA_TYPE_IMAGE_QCOW2
    )
    assert (
        HubLayerMeta(
            name="ubuntu",
            kind="cloud-image",
            disk_format="qcow2",
            arch="x86_64",
            media_type=MEDIA_TYPE_IMAGE_QCOW2,
        ).resolved_media_type()
        == MEDIA_TYPE_IMAGE_QCOW2
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {
            "name": "runtime-layer",
            "kind": "squashfs",
            "media_type": MEDIA_TYPE_BUILDKIT_CACHE,
        },
        {
            "name": "ubuntu",
            "kind": "cloud-image",
            "disk_format": "qcow2",
            "arch": "x86_64",
            "media_type": MEDIA_TYPE_BUILDKIT_CACHE,
        },
    ],
)
def test_layer_meta_rejects_unsupported_or_kind_inconsistent_media_type(kwargs: dict):
    with pytest.raises(ValueError, match="media_type"):
        HubLayerMeta(**kwargs)


@pytest.mark.parametrize("media_type", [MEDIA_TYPE_BUILDKIT_CACHE, MEDIA_TYPE_LAYER_SQUASHFS, None])
def test_unqualified_buildkit_cache_registration_is_retired(media_type: str | None):
    # Mandatory BuildKit cache now has only project/package/key-bound uploads;
    # the retired cache media type itself is no longer an accepted legacy type.
    with pytest.raises(ValueError, match="legacy cache registration is retired|media_type"):
        HubLayerMeta(
            name="dockerfile-cache", kind=KIND_BUILDKIT_CACHE, chain_id="sha256:" + "d" * 64, media_type=media_type
        )


def test_cloud_image_requires_disk_format():
    with pytest.raises(ValueError):
        HubLayerMeta(name="ubuntu", kind="cloud-image", disk_format=None)


def test_new_cloud_image_requires_arch_but_legacy_layer_can_remain_unknown():
    with pytest.raises(ValueError, match="arch"):
        HubLayerMeta(name="ubuntu", kind="cloud-image", disk_format="qcow2")
    assert HubLayerMeta(name="legacy-layer", kind="squashfs").arch is None


def test_layer_cannot_declare_disk_format():
    with pytest.raises(ValueError):
        HubLayerMeta(name="torch", kind="squashfs", disk_format="qcow2")


def test_layer_dict_exposes_public_base_descriptor_but_redacts_foreign_ownership():
    base_image_digest = "sha256:" + "b" * 64
    row = PalimpsestHubLayer(
        blob_digest="sha256:" + "a" * 64,
        blob_md5=None,
        size_bytes=1024,
        media_type=MEDIA_TYPE_LAYER_SQUASHFS,
        config_digest="sha256:" + "c" * 64,
        name="runtime-layer",
        kind="squashfs",
        config_json={"base_image_digest": base_image_digest, "private_legacy_field": "do-not-return"},
        project_id="owner-project",
        created_by="owner-user",
        is_published=True,
    )

    data = hub_api._layer_dict(row)

    assert data["base_image_digest"] == base_image_digest
    assert data["config_json"]["base_image_digest"] == base_image_digest
    foreign = hub_api._layer_dict(row, {"project_id": "another-project"})
    assert foreign["project_id"] is None and foreign["created_by"] is None
    assert foreign["base_image_digest"] == base_image_digest
    assert "private_legacy_field" not in foreign["config_json"]
    owner = hub_api._layer_dict(row, {"project_id": "owner-project"})
    assert owner["project_id"] == "owner-project" and owner["created_by"] == "owner-user"


def test_buildkit_cache_download_filename_uses_tar_extension():
    row = PalimpsestHubLayer(
        blob_digest="sha256:" + "a" * 64,
        blob_md5=None,
        size_bytes=1024,
        media_type=MEDIA_TYPE_BUILDKIT_CACHE,
        config_digest="sha256:" + "c" * 64,
        name="dockerfile-cache",
        kind=KIND_BUILDKIT_CACHE,
        config_json={},
        is_published=False,
    )

    assert hub_api._hub_blob_filename(row) == "dockerfile-cache.tar"


@pytest.mark.asyncio
async def test_upload_remains_retryable_after_blob_promotion_precedes_registration(
    store: LocalPathBlobStore, monkeypatch: pytest.MonkeyPatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hub_api, "get_session_factory", lambda: factory)
    monkeypatch.setattr(hub_api, "get_blob_store", lambda: store)
    identity = {"project_id": "alpha", "user_id": "member"}
    payload = b"retryable layer bytes"
    digest = _sha256(payload)
    session_id = (await start_upload(HubUploadStartRequest(digest=digest), identity))["session_id"]
    store.upload_path(session_id).write_bytes(payload)
    async with factory() as session:
        upload = await session.get(PalimpsestHubUpload, session_id)
        upload.received_bytes = len(payload)
        await session.commit()
    request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": f"/v1/uploads/{session_id}",
            "headers": [(b"upload-offset", str(len(payload)).encode())],
        }
    )
    descriptor = HubLayerMeta(name="retryable", kind="squashfs")
    compute = hub_api.compute_config_digest

    def registration_fails(config):
        raise RuntimeError("database registration interrupted")

    monkeypatch.setattr(hub_api, "compute_config_digest", registration_fails)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            await finalize_upload(session_id, descriptor, request, identity)
        assert store.upload_path(session_id).read_bytes() == payload
        assert not store.exists(digest)
        monkeypatch.setattr(hub_api, "compute_config_digest", compute)
        registered = await finalize_upload(session_id, descriptor, request, identity)
        assert registered["blob_digest"] == digest
        assert b"".join(store.iter_blob(digest)) == payload
        assert not store.upload_path(session_id).exists()
        async with factory() as session:
            assert await session.get(PalimpsestHubUpload, session_id) is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_upload_unknown_commit_outcome_retains_cas_and_verified_staging(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Inject an unknown COMMIT outcome, not a real server-side delayed commit."""
    engine, factory = await _prepared_hub(tmp_path, "unknown-upload-commit.sqlite", store, monkeypatch)
    identity = {"project_id": "alpha", "user_id": "member"}
    payload = b"verified layer with unknown registration outcome"
    digest = _sha256(payload)
    session_id = (await start_upload(HubUploadStartRequest(digest=digest), identity))["session_id"]
    store.upload_path(session_id).write_bytes(payload)
    async with factory() as session:
        upload = await session.get(PalimpsestHubUpload, session_id)
        upload.received_bytes = len(payload)
        await session.commit()
    request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": f"/v1/uploads/{session_id}",
            "headers": [(b"upload-offset", str(len(payload)).encode())],
        }
    )
    failure = OperationalError("COMMIT", {}, TimeoutError("unknown COMMIT outcome"), connection_invalidated=True)

    async def unknown_commit(session):
        # Installed after all setup commits; this is the prepared registration transaction.
        assert await session.scalar(select(PalimpsestHubLayer).where(PalimpsestHubLayer.blob_digest == digest))
        raise failure

    monkeypatch.setattr(AsyncSession, "commit", unknown_commit)
    try:
        with pytest.raises(OperationalError) as raised:
            await finalize_upload(session_id, HubLayerMeta(name="unknown-outcome"), request, identity)
        assert raised.value is failure
        async with factory() as session:
            # Absence in a new read is deliberately NOT proof the original COMMIT rolled back.
            assert not await blob_referenced(session, digest)
            upload = await session.get(PalimpsestHubUpload, session_id)
            assert upload is not None and upload.received_bytes == len(payload)
        assert store.upload_path(session_id).read_bytes() == payload
        retained = store.blob_path(digest).read_bytes()
        assert retained == payload and _sha256(retained) == digest
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_concurrent_identical_uploads_register_one_blob_and_both_projects(
    store: LocalPathBlobStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hub.sqlite'}")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(hub_api, "get_session_factory", lambda: factory)
    monkeypatch.setattr(hub_api, "get_blob_store", lambda: store)
    payload = b"same bytes for two projects"
    digest = _sha256(payload)
    requests = []
    for project in ("alpha", "beta"):
        identity = {"project_id": project, "user_id": "member"}
        session_id = (await start_upload(HubUploadStartRequest(digest=digest), identity))["session_id"]
        store.upload_path(session_id).write_bytes(payload)
        async with factory() as session:
            upload = await session.get(PalimpsestHubUpload, session_id)
            upload.received_bytes = len(payload)
            await session.commit()
        request = Request(
            {
                "type": "http",
                "method": "PUT",
                "path": f"/v1/uploads/{session_id}",
                "headers": [(b"upload-offset", str(len(payload)).encode())],
            }
        )
        requests.append((session_id, request, identity))
    try:
        results = await asyncio.gather(
            *(
                finalize_upload(session_id, HubLayerMeta(name="shared", kind="squashfs"), request, identity)
                for session_id, request, identity in requests
            )
        )
        assert [result["blob_digest"] for result in results] == [digest, digest]
        async with factory() as session:
            assert len((await session.execute(select(PalimpsestHubLayer))).scalars().all()) == 1
            for project in ("alpha", "beta"):
                assert await hub_api._load_visible(session, digest, {"project_id": project}) is not None
        assert b"".join(store.iter_blob(digest)) == payload
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_finalize_rejects_non_admin_publication():
    request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": "/v1/uploads/" + "a" * 32,
            "headers": [],
        }
    )
    with pytest.raises(HTTPException) as exc_info:
        await finalize_upload(
            "a" * 32,
            HubLayerMeta(name="torch", kind="squashfs", is_published=True),
            request,
            {"project_id": "project-1", "is_system_admin": False},
        )
    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_private_blob_can_be_registered_by_another_project(
    store: LocalPathBlobStore, monkeypatch: pytest.MonkeyPatch
):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("palimpsest_hub.api.hub.get_session_factory", lambda: factory)
    monkeypatch.setattr("palimpsest_hub.api.hub.get_blob_store", lambda: store)

    payload = b"shared private layer bytes"
    digest = _put_blob(store, payload)
    meta = HubLayerMeta(name="shared-layer", kind="squashfs")
    config = {
        "name": meta.name,
        "kind": meta.kind,
        "ubuntu_base": meta.ubuntu_base,
        "python_version": meta.python_version,
        "parent_digest": meta.parent_digest,
        "chain_id": meta.chain_id,
        "blob_digest": digest,
        "disk_format": meta.disk_format,
        "arch": None,
        "os_variant": meta.os_variant,
        "base_image_digest": meta.base_image_digest,
    }
    async with factory() as session:
        session.add(
            PalimpsestHubLayer(
                blob_digest=digest,
                blob_md5=None,
                size_bytes=len(payload),
                media_type=MEDIA_TYPE_LAYER_SQUASHFS,
                arch=None,
                config_digest=compute_config_digest(config),
                name=meta.name,
                kind=meta.kind,
                config_json=config,
                project_id="project-a",
                is_published=False,
                created_by="user-a",
            )
        )
        await session.commit()

    project_b = {
        "project_id": "project-b",
        "user_id": "user-b",
        "is_system_admin": False,
    }
    started = await start_upload(HubUploadStartRequest(digest=digest), project_b)
    assert started["completed"] is False
    session_id = started["session_id"]
    assert session_id

    store.upload_path(session_id).write_bytes(payload)
    async with factory() as session:
        upload = await session.get(PalimpsestHubUpload, session_id)
        assert upload is not None
        upload.received_bytes = len(payload)
        await session.commit()

    request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": f"/v1/uploads/{session_id}",
            "headers": [(b"upload-offset", str(len(payload)).encode())],
        }
    )
    finalized = await finalize_upload(session_id, meta, request, project_b)
    assert finalized["already_present"] is True

    async with factory() as session:
        layers = (await session.execute(select(PalimpsestHubLayer))).scalars().all()
        access = await session.get(PalimpsestHubLayerAccess, (digest, "project-b"))
    assert len(layers) == 1
    assert access is not None
    assert access.created_by == "user-b"

    project_c = {
        "project_id": "project-c",
        "user_id": "user-c",
        "is_system_admin": False,
    }
    incompatible = HubLayerMeta(
        name="runtime-pack",
        kind="squashfs",
        chain_id="sha256:" + "c" * 64,
        base_image_digest="sha256:" + "d" * 64,
        arch="x86_64",
    )
    retry = await start_upload(HubUploadStartRequest(digest=digest), project_c)
    retry_id = retry["session_id"]
    assert retry_id
    store.upload_path(retry_id).write_bytes(payload)
    async with factory() as session:
        upload = await session.get(PalimpsestHubUpload, retry_id)
        assert upload is not None
        upload.received_bytes = len(payload)
        await session.commit()
    retry_request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": f"/v1/uploads/{retry_id}",
            "headers": [(b"upload-offset", str(len(payload)).encode())],
        }
    )
    with pytest.raises(HTTPException) as conflict:
        await finalize_upload(retry_id, incompatible, retry_request, project_c)
    assert conflict.value.status_code == 409
    assert "incompatible descriptor fields" in str(conflict.value.detail)
    async with factory() as session:
        assert await session.get(PalimpsestHubLayerAccess, (digest, "project-c")) is None
    await engine.dispose()


@pytest.mark.asyncio
async def test_unscoped_upload_session_is_not_claimable_by_project():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            session.add(PalimpsestHubUpload(id="b" * 32, received_bytes=0, project_id=None))
            await session.commit()
            with pytest.raises(HTTPException) as denied:
                await hub_api._owned_upload(session, "b" * 32, {"project_id": "project-b"})
            assert denied.value.status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_export_download_ticket_resumes_real_bytes_and_rechecks_download_authority(store, monkeypatch):
    export_id = UUID("11111111-1111-1111-1111-111111111111")
    payload_bytes = bytes(range(256)) * 16
    digest = _put_blob(store, payload_bytes)
    token = "t" * 32
    ticket = {
        "export_id": str(export_id),
        "project_id": "project-1",
        "user_id": "user-1",
        "digest": digest,
        "expires_at": int(time.time()) + 60,
    }

    class FakeRedis:
        async def get(self, key):
            return json.dumps(ticket)

    async def fake_get_redis():
        return FakeRedis()

    async def fake_get_project_export(project_id, requested_export_id):
        return object()

    capabilities = {"palimpsest-download_user"}

    def current_owner(user_id, project_id):
        assert (user_id, project_id) == ("user-1", "project-1")
        return {"package_actions": {"packages:read"} if "palimpsest-download_user" in capabilities else set()}

    monkeypatch.setattr(hub_api, "get_redis", fake_get_redis)
    monkeypatch.setattr(hub_api, "get_project_export", fake_get_project_export)
    monkeypatch.setattr(hub_api, "validate_package_owner", current_owner)
    monkeypatch.setattr(
        hub_api,
        "_complete_export_blob",
        lambda row, blob_store: (digest, len(payload_bytes), "export.qcow2", "application/octet-stream"),
    )
    monkeypatch.setattr(hub_api, "_store_or_503", lambda: store)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": f"/v1/image-exports/{export_id}/download",
            "headers": [(b"range", b"bytes=1024-2047")],
        }
    )
    result = await hub_api.download_image_export_with_token(export_id, request, token)
    assert result.status_code == 206
    assert result.headers["content-range"] == "bytes 1024-2047/4096"
    assert result.headers["cache-control"] == "no-store"
    assert b"".join([chunk async for chunk in result.body_iterator]) == payload_bytes[1024:2048]
    capabilities.clear()
    with pytest.raises(HTTPException) as denied:
        await hub_api.download_image_export_with_token(export_id, request, token)
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_export_ticket_deadline_is_fixed_and_wrong_export_does_not_refresh(monkeypatch: pytest.MonkeyPatch):
    export_id = UUID("11111111-1111-1111-1111-111111111111")
    wrong_export_id = UUID("22222222-2222-2222-2222-222222222222")
    digest = "sha256:" + "c" * 64

    class FakeRedis:
        async def get(self, key: str):
            return json.dumps(
                {
                    "export_id": str(export_id),
                    "project_id": "project-1",
                    "digest": digest,
                    "expires_at": int(time.time()) + 60,
                }
            )

    async def fake_redis():
        return FakeRedis()

    monkeypatch.setattr(hub_api, "get_redis", fake_redis)
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    with pytest.raises(HTTPException) as rejected:
        await hub_api.download_image_export_with_token(wrong_export_id, request, "t" * 32)
    assert rejected.value.status_code == 404

    class ExpiredRedis:
        async def get(self, key: str):
            return json.dumps(
                {"export_id": str(export_id), "project_id": "project-1", "digest": digest, "expires_at": 0}
            )

    async def expired_redis():
        return ExpiredRedis()

    monkeypatch.setattr(hub_api, "get_redis", expired_redis)
    with pytest.raises(HTTPException) as expired:
        await hub_api.download_image_export_with_token(export_id, request, "t" * 32)
    assert expired.value.status_code == 404


@pytest.mark.asyncio
async def test_export_ticket_records_original_absolute_deadline(monkeypatch: pytest.MonkeyPatch):
    export_id = UUID("33333333-3333-3333-3333-333333333333")
    digest = "sha256:" + "d" * 64
    captured: dict[str, object] = {}

    class FakeRedis:
        async def setex(self, key: str, ttl: int, payload: str):
            captured.update(key=key, ttl=ttl, payload=json.loads(payload))

    class Export:
        id = str(export_id)

    async def fake_redis():
        return FakeRedis()

    async def fake_export(project_id: str, requested_export_id: str):
        assert (project_id, requested_export_id) == ("project-1", str(export_id))
        return Export()

    monkeypatch.setattr(hub_api, "get_redis", fake_redis)
    monkeypatch.setattr(hub_api, "get_project_export", fake_export)
    monkeypatch.setattr(hub_api, "_store_or_503", lambda: object())
    monkeypatch.setattr(
        hub_api, "_complete_export_blob", lambda row, store: (digest, 1, "x", "application/octet-stream")
    )
    before = int(time.time())
    issued = Response()
    result = await hub_api.create_image_export_download_token(
        export_id, issued, {"project_id": "project-1", "user_id": "owner"}
    )
    assert result["expires_in"] == 60
    assert issued.headers["cache-control"] == "no-store"
    assert captured["ttl"] == 60
    assert before + 60 <= captured["payload"]["expires_at"] <= int(time.time()) + 60


def test_changed_publication_source_cannot_create_misaddressed_cas_bytes(store: LocalPathBlobStore):
    source = store.root / "staged"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"original")
    inspected = store.inspect_file(source, max_bytes=1024)
    source.write_bytes(b"modified")
    with pytest.raises(HubDigestMismatch):
        store.publish_verified(source, inspected)
    assert source.read_bytes() == b"modified"
    assert not store.exists(inspected.blob_digest)


def test_failed_shared_blob_repair_does_not_unlink_preexisting_bytes(store: LocalPathBlobStore):
    source = store.root / "staged"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"verified original")
    inspected = store.inspect_file(source, max_bytes=1024)
    target = store.blob_path(inspected.blob_digest)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"preexisting bytes retained for diagnosis")
    source.unlink()
    with pytest.raises(FileNotFoundError):
        store.publish_verified(source, inspected)
    assert target.read_bytes() == b"preexisting bytes retained for diagnosis"


@pytest.mark.asyncio
async def test_private_artifact_visibility_is_exact_on_case_insensitive_legacy_schema(tmp_path: Path, monkeypatch):
    from sqlalchemy import MetaData, String

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'legacy-case.sqlite'}")
    metadata = MetaData()
    for table in Base.metadata.sorted_tables:
        table.to_metadata(metadata)
    for name in ("palimpsest_hub_layers", "palimpsest_hub_layer_access"):
        metadata.tables[name].c.project_id.type = String(64, collation="NOCASE")
    async with engine.begin() as connection:
        await connection.run_sync(metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    store = LocalPathBlobStore(tmp_path / "cas")
    payload = b"case-bound private bytes"
    digest = _put_blob(store, payload)
    async with factory() as session:
        session.add(
            PalimpsestHubLayer(
                blob_digest=digest,
                size_bytes=len(payload),
                media_type=MEDIA_TYPE_LAYER_SQUASHFS,
                config_digest=_sha256(b"config"),
                name="private",
                kind="squashfs",
                config_json={},
                project_id="Project-A",
                is_published=False,
            )
        )
        session.add(PalimpsestHubLayerAccess(blob_digest=digest, project_id="Granted-A"))
        await session.commit()
    monkeypatch.setattr(hub_api, "get_session_factory", lambda: factory)
    monkeypatch.setattr(hub_api, "get_blob_store", lambda: store)

    async def identity(request: Request):
        return {"project_id": request.headers["x-project-id"], "user_id": "member"}

    app.dependency_overrides[hub_api._legacy_inventory] = identity
    app.dependency_overrides[hub_api._legacy_download] = identity
    app.dependency_overrides[hub_api._legacy_writer] = identity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            for project in ("Project-A", "Granted-A"):
                allowed = await client.get(f"/v1/layers/{digest}/blob", headers={"X-Project-Id": project})
                assert allowed.status_code == 200 and allowed.content == payload
            for project in ("project-a", "granted-a"):
                headers = {"X-Project-Id": project}
                assert (await client.get("/v1/layers", headers=headers)).json() == []
                assert (await client.get(f"/v1/layers/{digest}/blob", headers=headers)).status_code == 404
            for project in ("project-a", "Granted-A", "granted-a"):
                rejected = await client.patch(
                    f"/v1/layers/{digest}",
                    headers={"X-Project-Id": project, "If-Match": _sha256(b"config")},
                    json={"name": "not-owned"},
                )
                assert rejected.status_code == 404
                assert "private" not in rejected.text
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def test_package_error_request_identity_is_server_generated_and_no_store():
    client = TestClient(app)
    response = client.post(
        "/v1/projects/alpha/uploads",
        params={"package": "test"},
        json={},
        headers={"X-Request-Id": "untrusted-request-value"},
    )
    assert response.status_code == 401
    identity = response.json()["error"]["request_id"]
    assert UUID(identity).hex == identity and identity != "untrusted-request-value"
    assert response.headers["x-request-id"] == identity
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_legacy_upload_remains_private_to_its_original_member(tmp_path: Path, store, monkeypatch):
    engine, factory = await _prepared_hub(tmp_path, "upload-owner.sqlite", store, monkeypatch)
    upload_id = "f" * 32
    store.start_upload(upload_id)
    async with factory() as session:
        session.add(PalimpsestHubUpload(id=upload_id, project_id="shared-project", created_by="owner"))
        await session.commit()

    async def identity(request: Request):
        return {"project_id": "shared-project", "user_id": request.headers["x-owner"]}

    app.dependency_overrides[hub_api._legacy_writer] = identity
    app.dependency_overrides[hub_api._upload_reader] = identity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            owner = await client.get(f"/v1/uploads/{upload_id}", headers={"X-Owner": "owner"})
            assert owner.status_code == 200 and owner.json()["session_id"] == upload_id
            other = {"X-Owner": "another-member"}
            assert (await client.get(f"/v1/uploads/{upload_id}", headers=other)).status_code == 404
            assert (await client.delete(f"/v1/uploads/{upload_id}", headers=other)).status_code == 404
            assert store.upload_path(upload_id).exists()
            async with factory() as session:
                assert (await session.get(PalimpsestHubUpload, upload_id)).created_by == "owner"
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


def test_app_assets_http_allowlist_includes_package_console_without_arbitrary_files(tmp_path, monkeypatch):
    from palimpsest_hub import main as hub_main

    public_assets = (
        "hub.js",
        "hub.css",
        "hub-packages.js",
        "hub-playbooks.js",
        "hub-image-jobs.js",
        "hub-base-migrations.js",
        "hub-layer-compositions.js",
    )
    for asset in (*public_assets, "private.js"):
        (tmp_path / asset).write_text("fixture asset", encoding="utf-8")
    monkeypatch.setattr(hub_main, "_APP_FILES", tmp_path)
    client = TestClient(app)
    for asset in public_assets:
        response = client.get("/app/" + asset)
        assert response.status_code == 200 and response.text == "fixture asset"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert "default-src 'none'" in response.headers["content-security-policy"]
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert client.get("/app/private.js").status_code == 404


@pytest.mark.asyncio
async def test_me_http_success_and_auth_errors_are_not_cacheable(monkeypatch):
    from palimpsest_hub import auth

    identity = {
        "user_id": "member",
        "project_id": "alpha",
        "project_name": "Alpha",
        "roles": ["member"],
        "is_system_admin": False,
        "token": "identity-secret",
        "auth_ref": "private-auth-reference",
    }
    monkeypatch.setattr(auth, "validate_token", lambda token, project: identity)
    state = {"status": 200}

    async def current_member(token_info):
        if state["status"] != 200:
            raise HTTPException(status_code=state["status"], detail="Current authority unavailable")
        return {**token_info, "package_actions": frozenset({"packages:inventory"})}

    monkeypatch.setattr(hub_api, "get_package_manager_info", current_member)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
        missing = await client.get("/v1/me")
        assert missing.status_code == 401 and missing.headers["cache-control"] == "no-store"
        headers = {"X-Auth-Token": "identity-secret"}
        success = await client.get("/v1/me", headers=headers)
        assert success.status_code == 200 and success.headers["cache-control"] == "no-store"
        assert "identity-secret" not in success.text and "private-auth-reference" not in success.text
        assert success.json() == {
            "user_id": "member",
            "project_id": "alpha",
            "project_name": "Alpha",
            "roles": ["member"],
            "is_system_admin": False,
            "capabilities": {"inventory": True, "download": False, "upload": False, "delete": False, "build": False},
        }
        state["status"] = 403
        denied = await client.get("/v1/me", headers=headers)
        assert denied.status_code == 200 and denied.headers["cache-control"] == "no-store"
        assert not any(denied.json()["capabilities"].values())
        state["status"] = 503
        unavailable = await client.get("/v1/me", headers=headers)
        assert unavailable.status_code == 503 and unavailable.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("system_admin", "actions", "expected"),
    [
        (
            False,
            {"packages:write"},
            {"inventory": False, "download": False, "upload": True, "delete": False, "build": True},
        ),
        (
            False,
            {"packages:read"},
            {"inventory": False, "download": True, "upload": False, "delete": False, "build": False},
        ),
        (False, set(), {"inventory": False, "download": False, "upload": False, "delete": False, "build": False}),
        (True, set(), {"inventory": False, "download": False, "upload": False, "delete": False, "build": False}),
        (
            True,
            {"packages:write"},
            {"inventory": False, "download": False, "upload": True, "delete": False, "build": True},
        ),
    ],
)
async def test_me_capabilities_do_not_infer_extra_authority(monkeypatch, system_admin, actions, expected):

    async def current_member(token_info):
        return {
            **token_info,
            "is_package_system_admin": system_admin,
            "package_actions": set(actions) | ({"system:manage"} if system_admin else set()),
        }

    monkeypatch.setattr(hub_api, "get_package_manager_info", current_member)
    identity = {"user_id": "member", "project_id": "alpha", "roles": ["admin"], "is_system_admin": system_admin}
    context = await hub_api.get_hub_identity(identity)
    assert context["capabilities"] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["reader", "member", "manager", "admin"])
async def test_me_projects_standard_management_actions_not_system_flag(monkeypatch, tmp_path, role):
    from palimpsest_hub import policy as native_policy

    policy_file = tmp_path / "policy.yaml"
    policy_file.write_text("{}\n")
    policy_settings = SimpleNamespace(
        oslo_policy_policy_file=str(policy_file),
        oslo_policy_policy_dirs=(),
    )
    monkeypatch.setattr(native_policy, "get_settings", lambda: policy_settings)
    actions = native_policy.allowed_actions([role], "alpha")

    async def current_member(token_info):
        return {
            **token_info,
            "package_actions": actions,
            "is_package_system_admin": False,
        }

    monkeypatch.setattr(hub_api, "get_package_manager_info", current_member)
    identity = {"user_id": "project-human", "project_id": "alpha", "roles": [role], "is_system_admin": False}
    value = await hub_api.get_hub_identity(identity)
    assert value["is_system_admin"] is False
    assert value["capabilities"] == {
        "inventory": True,
        "download": True,
        "upload": role != "reader",
        "delete": role in {"manager", "admin"},
        "build": role != "reader",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/v1/images", "/v1/layers"])
async def test_management_pagination_filters_before_offset_and_preserves_visibility(tmp_path, store, monkeypatch, path):
    engine, factory = await _prepared_hub(tmp_path, "management.sqlite", store, monkeypatch)
    descriptors = [
        ("owner", {}),
        ("granted", {"project_id": "beta"}),
        ("public", {"project_id": "beta", "is_published": True}),
        ("hidden", {"project_id": "beta"}),
        ("other-arch", {"arch": "aarch64"}),
        ("other-format", {"disk_format": "raw"}),
        ("other-base", {"ubuntu_base": "ubuntu-22.04"}),
        ("other-variant", {"os_variant": "server"}),
        ("generic-layer", {"kind": "squashfs", "disk_format": None, "media_type": MEDIA_TYPE_LAYER_SQUASHFS}),
    ]
    async with factory() as session:
        for index, (name, changes) in enumerate(descriptors, start=1):
            values = {
                "id": index,
                "blob_digest": _sha256(name.encode()),
                "size_bytes": 1,
                "config_digest": _sha256(("config-" + name).encode()),
                "config_json": {},
                "name": name,
                "kind": "cloud-image",
                "media_type": MEDIA_TYPE_IMAGE_QCOW2,
                "project_id": "alpha",
                "created_by": "owner",
                "is_published": False,
                "arch": "x86_64",
                "disk_format": "qcow2",
                "ubuntu_base": "ubuntu-24.04",
                "os_variant": "minimal",
            }
            session.add(PalimpsestHubLayer(**(values | changes)))
        session.add(PalimpsestHubLayerAccess(blob_digest=_sha256(b"granted"), project_id="alpha"))
        await session.commit()

    async def identity():
        return {"project_id": "alpha", "user_id": "owner", "is_system_admin": False}

    app.dependency_overrides[hub_api._legacy_inventory] = identity
    filters = {"arch": "x86_64", "disk_format": "qcow2", "ubuntu_base": "ubuntu-24.04", "os_variant": "minimal"}
    expected = ["public", "granted", "owner"]
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            unfiltered = await client.get(path)
            assert unfiltered.status_code == 200, unfiltered.text
            names = [row["name"] for row in unfiltered.json()]
            assert "hidden" not in names
            assert ("generic-layer" in names) == (path == "/v1/layers")
            for key, excluded in (
                ("arch", "other-arch"),
                ("disk_format", "other-format"),
                ("ubuntu_base", "other-base"),
                ("os_variant", "other-variant"),
            ):
                filtered = await client.get(path, params={key: filters[key]})
                assert filtered.status_code == 200, filtered.text
                names = [row["name"] for row in filtered.json()]
                assert excluded not in names and "hidden" not in names
                assert set(expected) <= set(names)
            all_rows = await client.get(path, params=filters | {"limit": 200, "offset": 0})
            assert all_rows.status_code == 200, all_rows.text
            assert [row["name"] for row in all_rows.json()] == expected
            first = await client.get(path, params=filters | {"limit": 1})
            assert [row["name"] for row in first.json()] == expected[:1]
            second = await client.get(path, params=filters | {"limit": 2, "offset": 1})
            assert [row["name"] for row in second.json()] == expected[1:3]
            repeated = await client.get(path, params=filters | {"limit": 2, "offset": 1})
            assert repeated.json() == second.json()
            empty = await client.get(path, params=filters | {"offset": len(expected)})
            assert empty.status_code == 200 and empty.json() == []
            for row in all_rows.json():
                if row["name"] in {"public", "granted"}:
                    assert row["project_id"] is None and row["created_by"] is None
            if path == "/v1/layers":
                named = await client.get(path, params=filters | {"name": "owner", "kind": "cloud-image"})
                assert [row["name"] for row in named.json()] == ["owner"]
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.parametrize("path", ["/v1/images", "/v1/layers"])
@pytest.mark.parametrize(
    "params",
    [
        {"limit": 0},
        {"limit": 201},
        {"offset": -1},
        {"offset": "1.5"},
        {"arch": "armv7"},
        {"disk_format": "unknown"},
        {"ubuntu_base": "../ubuntu"},
        {"os_variant": "../private"},
    ],
)
def test_management_rejects_invalid_pagination_and_metadata_before_query(monkeypatch, path, params):
    async def identity():
        return {"project_id": "alpha", "user_id": "owner"}

    def no_query():
        pytest.fail("invalid management query reached the database")

    monkeypatch.setattr(hub_api, "get_session_factory", no_query)
    app.dependency_overrides[hub_api._legacy_inventory] = identity
    try:
        assert TestClient(app).get(path, params=params).status_code == 422
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("inventory", [False, True])
async def test_declared_digest_shortcut_requires_inventory_and_write_only_repeat_validates_descriptor(
    tmp_path, store, monkeypatch, inventory
):
    engine, factory = await _prepared_hub(tmp_path, "declared-digest.sqlite", store, monkeypatch)
    payload = b"registered upload bytes"
    digest = _put_blob(store, payload)
    async with factory() as session:
        session.add(
            PalimpsestHubLayer(
                blob_digest=digest,
                size_bytes=len(payload),
                media_type=MEDIA_TYPE_LAYER_SQUASHFS,
                config_digest=_sha256(b"upload config"),
                config_json={"name": "private-descriptor"},
                name="private-descriptor",
                kind="squashfs",
                project_id="alpha",
                created_by="owner",
                is_published=False,
            )
        )
        await session.commit()

    async def writer():
        return {
            "project_id": "alpha",
            "user_id": "publisher",
            "package_actions": {"packages:write", "packages:inventory"} if inventory else {"packages:write"},
        }

    app.dependency_overrides[hub_api._legacy_writer] = writer
    app.dependency_overrides[hub_api._upload_reader] = writer
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://fixture") as client:
            response = await client.post("/v1/uploads", json={"digest": digest})
            assert response.status_code == 200, response.text
            result = response.json()
            if inventory:
                assert result["completed"] is True and result["registered"] is True
                assert result["already_present"] is True and result["session_id"] is None
                assert result["blob_digest"] == digest
                assert result["registration"]["name"] == "private-descriptor"
                assert result["registration"]["project_id"] == "alpha"
            else:
                assert result["completed"] is False
                assert result.get("registration") is None
                assert "private-descriptor" not in response.text
                session_path = "/v1/uploads/" + result["session_id"]
                appended = await client.patch(session_path, content=payload, headers={"Upload-Offset": "0"})
                assert appended.status_code == 200, appended.text
                completed = await client.put(
                    session_path,
                    json={"name": "private-descriptor", "kind": "squashfs"},
                    headers={"Upload-Offset": str(len(payload))},
                )
                assert completed.status_code == 200, completed.text
                assert completed.json()["blob_digest"] == digest
                assert completed.json()["size_bytes"] == len(payload)
                assert completed.json()["already_present"] is True
                assert "private-descriptor" not in completed.text and completed.json().get("registration") is None
                assert (await client.get(session_path)).status_code == 404

                conflicting = await client.post("/v1/uploads", json={"digest": digest})
                conflict_path = "/v1/uploads/" + conflicting.json()["session_id"]
                assert (
                    await client.patch(conflict_path, content=payload, headers={"Upload-Offset": "0"})
                ).status_code == 200
                refused = await client.put(
                    conflict_path,
                    json={"name": "different-descriptor", "kind": "squashfs"},
                    headers={"Upload-Offset": str(len(payload))},
                )
                assert refused.status_code == 409
                assert "private-descriptor" not in refused.text
                assert (await client.delete(conflict_path)).status_code == 204
        async with factory() as session:
            row = await session.scalar(select(PalimpsestHubLayer).where(PalimpsestHubLayer.blob_digest == digest))
            assert row.name == "private-descriptor" and row.project_id == "alpha" and row.created_by == "owner"
            assert (await session.scalars(select(PalimpsestHubUpload))).all() == []
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


async def _upload_arch_fixture(client, payload: bytes, meta: dict, *, headers: dict | None = None):
    started = await client.post("/v1/uploads", json={}, headers=headers)
    assert started.status_code == 200, started.text
    upload = started.json()["session_id"]
    patched = await client.patch(
        f"/v1/uploads/{upload}", content=payload, headers={**(headers or {}), "Upload-Offset": "0"}
    )
    assert patched.status_code == 200, patched.text
    response = await client.put(
        f"/v1/uploads/{upload}", json=meta, headers={**(headers or {}), "Upload-Offset": str(len(payload))}
    )
    if response.status_code >= 400:
        aborted = await client.delete(f"/v1/uploads/{upload}", headers=headers)
        assert aborted.status_code == 204, aborted.text
    return response


@asynccontextmanager
async def _layer_patch_client(tmp_path, store, monkeypatch, *, admin=False):
    engine, factory = await _prepared_hub(tmp_path, "layer-patch.sqlite", store, monkeypatch)
    original = {
        "user_id": "original-human",
        "project_id": "operator-home" if admin else "Project-A",
        "token": "fixture-original-token",
        "auth_methods": ["password"],
        "is_system_admin": admin,
        "is_package_system_admin": admin,
        "package_actions": {"packages:inventory", "packages:read", "packages:write"},
    }
    if admin:
        original.update(target_project_id="Project-A")
        original["package_actions"].add("system:manage")
    state = {"current": {}}

    async def identity(request: Request):
        info = {**original, "package_actions": set(original["package_actions"])}
        if "x-project-id" in request.headers:
            field = "target_project_id" if admin else "project_id"
            info[field] = request.headers["x-project-id"]
        if state.get("authenticated") is not None:
            state["authenticated"].set()
        return info

    async def recheck(token_info):
        return {**token_info, **state["current"]}

    app.dependency_overrides[hub_api.get_package_manager_info] = identity
    monkeypatch.setattr(hub_api, "get_package_member_info", recheck)
    monkeypatch.setattr(hub_api, "revalidate_package_admin", recheck)

    def validate(token, project):
        if state.get("token_revoked"):
            raise HTTPException(status_code=401, detail="Original token is no longer valid")
        return {**original, "project_id": project}

    monkeypatch.setattr(hub_api, "validate_token", validate)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            yield client, factory, state, original
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_layer_patch_http_round_trip_preserves_bytes_and_structural_identity(tmp_path, store, monkeypatch):
    async with _layer_patch_client(tmp_path, store, monkeypatch) as (client, _, _, _):
        payload = b"exact immutable layer payload\x00\xff"
        registered = await _upload_arch_fixture(
            client, payload, {"name": "before", "arch": "x86_64", "ubuntu_base": "22.04"}
        )
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        assert (await client.get("/v1/layers")).json()[0]["config_digest"] == before["config_digest"]
        changes = {"name": "after", "ubuntu_base": "24.04", "python_version": "3.12", "os_variant": "server"}
        updated = await client.patch(
            f"/v1/layers/{digest}", headers={"If-Match": f'"{before["config_digest"]}"'}, json=changes
        )
        assert updated.status_code == 200, updated.text
        body = updated.json()
        assert all(body[field] == value for field, value in changes.items())
        assert body["config_digest"] == compute_config_digest({**before["config_json"], **changes})
        assert body["config_digest"] != before["config_digest"]
        assert updated.headers["etag"] == f'"{body["config_digest"]}"'
        for field in (
            "blob_digest",
            "blob_md5",
            "size_bytes",
            "kind",
            "arch",
            "disk_format",
            "media_type",
            "parent_digest",
            "base_image_digest",
            "chain_id",
            "project_id",
            "created_by",
            "created_at",
        ):
            assert body[field] == before[field]
        assert (await client.get(f"/v1/layers/{digest}")).json()["config_digest"] == body["config_digest"]
        assert (await client.get("/v1/layers")).json()[0]["name"] == "after"
        downloaded = await client.get(f"/v1/layers/{digest}/blob")
        assert downloaded.status_code == 200 and downloaded.content == payload
        assert _sha256(downloaded.content) == digest
        cleared = await client.patch(
            f"/v1/layers/{digest}",
            headers={"If-Match": body["config_digest"]},
            json={"ubuntu_base": None, "python_version": None, "os_variant": None},
        )
        assert cleared.status_code == 200, cleared.text
        assert all(cleared.json()[field] is None for field in ("ubuntu_base", "python_version", "os_variant"))


@pytest.mark.asyncio
async def test_layer_patch_requires_current_config_and_serializes_competing_updates(tmp_path, store, monkeypatch):
    async with _layer_patch_client(tmp_path, store, monkeypatch) as (client, _, _, _):
        registered = await _upload_arch_fixture(client, b"concurrent layer", {"name": "before"})
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        assert (await client.patch(f"/v1/layers/{digest}", json={"name": "missing"})).status_code == 428
        headers = {"If-Match": before["config_digest"]}
        competing = await asyncio.gather(
            client.patch(f"/v1/layers/{digest}", headers=headers, json={"name": "first"}),
            client.patch(f"/v1/layers/{digest}", headers=headers, json={"name": "second"}),
        )
        assert sorted(response.status_code for response in competing) == [200, 412]
        accepted = next(response.json() for response in competing if response.status_code == 200)
        assert (await client.get(f"/v1/layers/{digest}")).json()["name"] == accepted["name"]
        stale = await client.patch(f"/v1/layers/{digest}", headers=headers, json={"name": "stale"})
        assert stale.status_code == 412
        for condition in (
            "*",
            f'W/"{accepted["config_digest"]}"',
            f"{before['config_digest']}, {accepted['config_digest']}",
        ):
            denied = await client.patch(
                f"/v1/layers/{digest}", headers={"If-Match": condition}, json={"name": "invalid-condition"}
            )
            assert denied.status_code == 412


@pytest.mark.asyncio
@pytest.mark.parametrize("project", ["Project-B", "project-a", "Granted-Project"])
async def test_layer_patch_denies_foreign_and_shared_projects_without_metadata_leak(
    tmp_path, store, monkeypatch, project
):
    async with _layer_patch_client(tmp_path, store, monkeypatch) as (client, factory, _, _):
        registered = await _upload_arch_fixture(client, b"private owner bytes", {"name": "owner-private"})
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        async with factory() as session:
            session.add(PalimpsestHubLayerAccess(blob_digest=digest, project_id="Granted-Project"))
            await session.commit()
        headers = {"X-Project-Id": project, "If-Match": before["config_digest"]}
        if project == "Granted-Project":
            visible = await client.get(f"/v1/layers/{digest}", headers=headers)
            assert visible.status_code == 200
            assert visible.json()["project_id"] is None and visible.json()["created_by"] is None
            assert (await client.get(f"/v1/layers/{digest}/blob", headers=headers)).content == b"private owner bytes"
        rejected = await client.patch(f"/v1/layers/{digest}", headers=headers, json={"name": "foreign-edit"})
        assert rejected.status_code == 404
        assert "owner-private" not in rejected.text and "original-human" not in rejected.text
        assert (await client.get(f"/v1/layers/{digest}")).json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {"kind": "cloud-image"},
        {"arch": "aarch64"},
        {"parent_digest": "sha256:" + "a" * 64},
        {"base_image_digest": "sha256:" + "b" * 64},
        {"chain_id": "sha256:" + "c" * 64},
        {"blob_digest": "sha256:" + "d" * 64},
        {"config_digest": "sha256:" + "e" * 64},
        {"size_bytes": 1},
        {"blob_md5": "f" * 32},
        {"media_type": "application/octet-stream"},
        {"disk_format": "raw"},
        {"project_id": "Project-B"},
        {"config_json": {"arch": "aarch64"}},
        {"name": None},
        {"name": "INVALID"},
        {"ubuntu_base": "../escape"},
        {"python_version": "3"},
        {"os_variant": "../escape"},
        {"is_published": "true"},
        {},
    ],
)
async def test_layer_patch_rejects_structural_and_invalid_metadata(tmp_path, store, monkeypatch, changes):
    async with _layer_patch_client(tmp_path, store, monkeypatch) as (client, _, _, _):
        registered = await _upload_arch_fixture(client, b"unchanged layer", {"name": "before", "arch": "x86_64"})
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        rejected = await client.patch(
            f"/v1/layers/{digest}", headers={"If-Match": before["config_digest"]}, json=changes
        )
        assert rejected.status_code == 422, rejected.text
        assert (await client.get(f"/v1/layers/{digest}")).json() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True])
async def test_layer_patch_publication_requires_system_management_even_for_explicit_false(
    tmp_path, store, monkeypatch, published
):
    async with _layer_patch_client(tmp_path, store, monkeypatch) as (client, _, _, _):
        registered = await _upload_arch_fixture(client, b"member layer", {"name": "private"})
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        rejected = await client.patch(
            f"/v1/layers/{digest}",
            headers={"If-Match": before["config_digest"]},
            json={"name": "not-committed", "is_published": published},
        )
        assert rejected.status_code == 403
        assert (await client.get(f"/v1/layers/{digest}")).json() == before


@pytest.mark.asyncio
async def test_layer_patch_admin_publication_and_unpublication_preserve_original_target(tmp_path, store, monkeypatch):
    async with _layer_patch_client(tmp_path, store, monkeypatch, admin=True) as (client, _, _, original):
        snapshot = {**original, "package_actions": set(original["package_actions"])}
        registered = await _upload_arch_fixture(client, b"admin owned layer", {"name": "private"})
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        for published in (True, False):
            updated = await client.patch(
                f"/v1/layers/{digest}",
                headers={"If-Match": before["config_digest"]},
                json={"is_published": published},
            )
            assert updated.status_code == 200, updated.text
            expected = {key: value for key, value in before.items() if key not in {"ancestors", "chain_complete"}}
            assert updated.json() == {**expected, "is_published": published}
            foreign = await client.get(f"/v1/layers/{digest}", headers={"X-Project-Id": "Project-B"})
            assert foreign.status_code == (200 if published else 404)
            if published:
                assert foreign.json()["project_id"] is None and foreign.json()["created_by"] is None
                denied = await client.patch(
                    f"/v1/layers/{digest}",
                    headers={"X-Project-Id": "Project-B", "If-Match": before["config_digest"]},
                    json={"is_published": False},
                )
                assert denied.status_code == 404
        assert original == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("admin", [False, True])
@pytest.mark.parametrize("revocation", ["write", "subject", "project", "target", "system"])
@pytest.mark.parametrize("published", [False, True])
async def test_layer_patch_fresh_authority_revocation_rolls_back_all_changes(
    tmp_path, store, monkeypatch, admin, revocation, published
):
    async with _layer_patch_client(tmp_path, store, monkeypatch, admin=admin) as (client, _, state, _):
        registered = await _upload_arch_fixture(
            client, b"revocation layer", {"name": "before", "is_published": admin and not published}
        )
        assert registered.status_code == 200, registered.text
        digest = registered.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        if revocation == "write":
            state["current"] = {"package_actions": {"packages:read", "packages:inventory", "system:manage"}}
        elif revocation == "subject":
            state["current"] = {"user_id": "different-human"}
        elif revocation == "project":
            state["current"] = {"project_id": "different-token-scope"}
        elif revocation == "target":
            state["current"] = {"target_project_id": "Project-B"} if admin else {"project_id": "Project-B"}
        else:
            state["current"] = {"package_actions": {"packages:read", "packages:inventory", "packages:write"}}
        changes = {
            "name": "must-not-commit",
            **({"is_published": published} if admin or revocation == "system" else {}),
        }
        rejected = await client.patch(
            f"/v1/layers/{digest}", headers={"If-Match": before["config_digest"]}, json=changes
        )
        assert rejected.status_code == 403, rejected.text
        assert (await client.get(f"/v1/layers/{digest}")).json() == before
        assert (await client.get(f"/v1/layers/{digest}/blob")).content == b"revocation layer"


@pytest.mark.asyncio
async def test_layer_patch_rejects_token_revoked_while_waiting_for_blob_lock(tmp_path, store, monkeypatch):
    async with _layer_patch_client(tmp_path, store, monkeypatch) as (client, _, state, _):
        uploaded = await _upload_arch_fixture(client, b"revoked-token source", {"name": "before"})
        digest = uploaded.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        state["authenticated"] = asyncio.Event()
        async with hub_api._locked_blob(store, digest):
            pending = asyncio.create_task(
                client.patch(
                    f"/v1/layers/{digest}", headers={"If-Match": before["config_digest"]}, json={"name": "forbidden"}
                )
            )
            await asyncio.wait_for(state["authenticated"].wait(), timeout=5)
            state["token_revoked"] = True
        response = await asyncio.wait_for(pending, timeout=5)
        assert response.status_code == 401
        assert (await client.get(f"/v1/layers/{digest}")).json() == before
        assert (await client.get(f"/v1/layers/{digest}/blob")).content == b"revoked-token source"


@pytest.mark.asyncio
@pytest.mark.parametrize("reference", ["parent_digest", "base_image_digest"])
async def test_layer_patch_rejects_referenced_descriptor_retargeting(tmp_path, store, monkeypatch, reference):
    async with _layer_patch_client(tmp_path, store, monkeypatch, admin=True) as (client, _, _, _):
        meta = {"name": "base", "arch": "x86_64"}
        if reference == "base_image_digest":
            meta.update(kind="cloud-image", disk_format="qcow2")
        base = await _upload_arch_fixture(client, b"base layer bytes", meta)
        assert base.status_code == 200, base.text
        digest = base.json()["blob_digest"]
        child = await _upload_arch_fixture(
            client, b"dependent layer bytes", {"name": "child", "arch": "x86_64", reference: digest}
        )
        assert child.status_code == 200, child.text
        child_digest = child.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        child_before = (await client.get(f"/v1/layers/{child_digest}")).json()
        denied = await client.patch(
            f"/v1/layers/{digest}", headers={"If-Match": before["config_digest"]}, json={"os_variant": "ubuntu24.04"}
        )
        assert denied.status_code == 409
        assert (await client.get(f"/v1/layers/{digest}")).json() == before
        assert (await client.get(f"/v1/layers/{child_digest}")).json() == child_before
        published = await client.patch(
            f"/v1/layers/{digest}", headers={"If-Match": before["config_digest"]}, json={"is_published": True}
        )
        assert published.status_code == 200
        assert published.json()["config_digest"] == before["config_digest"]


@pytest.mark.asyncio
async def test_retained_instance_layer_allows_display_name_but_retains_source(tmp_path, store, monkeypatch):
    from palimpsest_hub.services.blob_references import retain_blob

    async with _layer_patch_client(tmp_path, store, monkeypatch, admin=True) as (client, factory, _, actor):
        payload = b"immutable reusable instance source"
        uploaded = await _upload_arch_fixture(client, payload, {"name": "retained", "arch": "x86_64"})
        digest = uploaded.json()["blob_digest"]
        before = (await client.get(f"/v1/layers/{digest}")).json()
        async with factory() as session:
            await retain_blob(session, digest, "instance", "retained-deleted-instance")
            await session.commit()
        renamed = await client.patch(
            f"/v1/layers/{digest}", headers={"If-Match": before["config_digest"]}, json={"name": "display-name"}
        )
        assert renamed.status_code == 200
        assert renamed.json()["config_digest"] != before["config_digest"]
        assert renamed.json()["blob_digest"] == digest and renamed.json()["arch"] == before["arch"]
        with pytest.raises(HTTPException) as deletion:
            await hub_api.delete_hub_layer(digest, actor)
        assert deletion.value.status_code == 409
        assert (await client.get(f"/v1/layers/{digest}")).json()["name"] == "display-name"
        assert (await client.get(f"/v1/layers/{digest}/blob")).content == payload


@pytest.mark.asyncio
async def test_layer_arch_survives_upload_short_circuit_filter_pagination_and_bundle(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine, _ = await _prepared_hub(tmp_path, "arch-source.sqlite", store, monkeypatch)

    async def identity(request: Request):
        return {
            "project_id": request.headers.get("x-project-id", "alpha"),
            "user_id": "member",
            "package_actions": {"packages:inventory", "packages:write", "packages:read"},
        }

    for dependency in (hub_api._legacy_writer, hub_api._legacy_inventory, hub_api._legacy_download):
        app.dependency_overrides[dependency] = identity
    destination_engine = None
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            entries = [("intel-one", "x86_64"), ("unknown", None), ("arm", "aarch64"), ("intel-two", "x86_64")]
            digests = {}
            for name, arch in entries:
                response = await _upload_arch_fixture(client, name.encode(), {"name": name, "arch": arch})
                assert response.status_code == 200, response.text
                digest = response.json()["blob_digest"]
                digests[name] = digest
                detail = (await client.get(f"/v1/layers/{digest}")).json()
                assert detail["arch"] == arch and detail["config_json"]["arch"] == arch
                short = await client.post("/v1/uploads", json={"digest": digest})
                assert short.status_code == 200 and short.json()["already_present"] is True
                assert short.json()["registration"]["arch"] == arch
                assert short.json()["registration"]["config_json"]["arch"] == arch
                assert (await client.get(f"/v1/layers/{digest}/blob")).content == name.encode()

            params = {"kind": "squashfs", "arch": "x86_64"}
            selected = (await client.get("/v1/layers", params=params)).json()
            assert [item["blob_digest"] for item in selected] == [digests["intel-two"], digests["intel-one"]]
            for offset, expected in ((0, [digests["intel-two"]]), (1, [digests["intel-one"]]), (2, [])):
                page = await client.get("/v1/layers", params={**params, "offset": offset, "limit": 1})
                assert page.status_code == 200
                assert [item["blob_digest"] for item in page.json()] == expected
            arm = (await client.get("/v1/layers", params={"kind": "squashfs", "arch": "aarch64"})).json()
            assert [item["blob_digest"] for item in arm] == [digests["arm"]]
            assert len((await client.get("/v1/layers", params={"kind": "squashfs"})).json()) == 4
            assert (await client.get("/v1/layers", params={**params, "arch": "unknown"})).status_code == 422
            assert (await client.get("/v1/layers", params=params, headers={"x-project-id": "beta"})).json() == []

            exported = await client.post("/v1/bundles", json={"refs": list(digests.values())})
            assert exported.status_code == 200, exported.text
            destination = LocalPathBlobStore(tmp_path / "arch-destination")
            destination_engine, _ = await _prepared_hub(tmp_path, "arch-destination.sqlite", destination, monkeypatch)
            imported = await client.post("/v1/bundles/import", files={"file": ("bundle.tar", exported.content)})
            assert imported.status_code == 200, imported.text
            assert imported.json()["skipped"] == [] and imported.json()["imported_count"] == 4
            for name, arch in entries:
                detail = (await client.get(f"/v1/layers/{digests[name]}")).json()
                assert detail["arch"] == arch and detail["config_json"]["arch"] == arch
                assert (await client.get(f"/v1/layers/{digests[name]}/blob")).content == name.encode()
    finally:
        app.dependency_overrides.clear()
        if destination_engine is not None:
            await destination_engine.dispose()
        await engine.dispose()


@pytest.mark.asyncio
async def test_registration_rejects_known_visible_arch_conflicts_without_inheriting_unknown(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    engine, _ = await _prepared_hub(tmp_path, "arch-validation.sqlite", store, monkeypatch)

    async def identity(request: Request):
        return {"project_id": request.headers.get("x-project-id", "alpha"), "user_id": "member"}

    app.dependency_overrides[hub_api._legacy_writer] = identity
    app.dependency_overrides[hub_api._legacy_inventory] = identity
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            base = await _upload_arch_fixture(
                client, b"intel base", {"name": "base", "kind": "cloud-image", "disk_format": "raw", "arch": "x86_64"}
            )
            assert base.status_code == 200, base.text
            base_digest = base.json()["blob_digest"]
            root = await _upload_arch_fixture(client, b"intel root", {"name": "root", "arch": "x86_64"})
            assert root.status_code == 200, root.text
            root_digest = root.json()["blob_digest"]
            middle = await _upload_arch_fixture(
                client, b"legacy middle", {"name": "middle", "parent_digest": root_digest}
            )
            assert middle.status_code == 200, middle.text
            middle_digest = middle.json()["blob_digest"]
            assert (await client.get(f"/v1/layers/{middle_digest}")).json()["arch"] is None
            for index, dependencies in enumerate(
                (
                    {"base_image_digest": base_digest},
                    {"parent_digest": middle_digest},
                    {"base_image_digest": base_digest, "parent_digest": middle_digest},
                )
            ):
                payload = f"contradictory-{index}".encode()
                rejected = await _upload_arch_fixture(
                    client, payload, {"name": "bad", "arch": "aarch64", **dependencies}
                )
                assert rejected.status_code == 422, rejected.text
                assert "architecture" in rejected.json()["detail"]
                assert (await client.get(f"/v1/layers/{_sha256(payload)}")).status_code == 404
                assert not store.exists(_sha256(payload))
            unknown = await _upload_arch_fixture(
                client, b"unknown manual bytes", {"name": "unknown", "base_image_digest": base_digest}
            )
            assert unknown.status_code == 200, unknown.text
            detail = (await client.get(f"/v1/layers/{unknown.json()['blob_digest']}")).json()
            assert detail["arch"] is None and detail["config_json"]["arch"] is None
            arm = await _upload_arch_fixture(client, b"arm root", {"name": "arm-root", "arch": "aarch64"})
            assert arm.status_code == 200, arm.text
            mixed = await _upload_arch_fixture(
                client,
                b"mixed unknown",
                {
                    "name": "mixed-unknown",
                    "parent_digest": arm.json()["blob_digest"],
                    "base_image_digest": base_digest,
                },
            )
            assert mixed.status_code == 422, mixed.text
            conflict = await _upload_arch_fixture(client, b"intel root", {"name": "root", "arch": "aarch64"})
            assert conflict.status_code == 409 and "arch" in conflict.json()["detail"]
            assert (await client.get(f"/v1/layers/{root_digest}")).json()["arch"] == "x86_64"
            # Hidden and absent dependencies must produce the same observable behavior.
            for index, dependency in enumerate((base_digest, _sha256(b"missing base"))):
                accepted = await _upload_arch_fixture(
                    client,
                    f"opaque-{index}".encode(),
                    {"name": f"opaque-{index}", "arch": "aarch64", "base_image_digest": dependency},
                    headers={"x-project-id": "beta"},
                )
                assert accepted.status_code == 200, accepted.text
            # Legacy rows remain readable, but new cloud uploads need an explicit target.
            unlabelled_base = await _upload_arch_fixture(
                client, b"legacy image", {"name": "legacy-base", "kind": "cloud-image", "disk_format": "raw"}
            )
            assert unlabelled_base.status_code == 422
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_bundle_import_rejects_mixed_known_arch_chain_without_publishing(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root_digest = _put_blob(store, b"intel parent bytes")
    leaf_digest = _put_blob(store, b"arm child bytes")
    chain = [
        BundleLayer(root_digest, len(b"intel parent bytes"), "intel", {"name": "intel", "arch": "x86_64"}),
        BundleLayer(
            leaf_digest,
            len(b"arm child bytes"),
            "arm",
            {
                "name": "arm",
                "arch": "aarch64",
                "parent_digest": root_digest,
            },
        ),
    ]
    payload = _gzip_bundle(store, chain)
    destination = LocalPathBlobStore(tmp_path / "mixed-destination")
    engine, factory = await _prepared_hub(tmp_path, "mixed-bundle.sqlite", destination, monkeypatch)
    try:
        response = await _import_bundle_over_http(payload)
        assert response.status_code == 422, response.text
        assert "architecture" in response.json()["detail"]
        async with factory() as session:
            assert (await session.execute(select(PalimpsestHubLayer))).scalars().all() == []
        assert not destination.exists(root_digest) and not destination.exists(leaf_digest)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bundle_import_rejects_conflicting_base_declared_in_later_manifest(
    store: LocalPathBlobStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    base_payload, layer_payload = b"later intel image", b"earlier arm layer"
    base_digest = _put_blob(store, base_payload)
    layer_digest = _put_blob(store, layer_payload)
    base = BundleLayer(
        base_digest,
        len(base_payload),
        "intel-base",
        {
            "name": "intel-base",
            "kind": "cloud-image",
            "disk_format": "qcow2",
            "arch": "x86_64",
        },
        media_type=MEDIA_TYPE_IMAGE_QCOW2,
    )
    layer = BundleLayer(
        layer_digest,
        len(layer_payload),
        "arm-layer",
        {
            "name": "arm-layer",
            "arch": "aarch64",
            "base_image_digest": base_digest,
        },
    )
    payload = b"".join(iter_bundle_tar(store, [[layer], [base]]))
    destination = LocalPathBlobStore(tmp_path / "later-base-destination")
    engine, factory = await _prepared_hub(tmp_path, "later-base.sqlite", destination, monkeypatch)
    try:
        response = await _import_bundle_over_http(payload)
        assert response.status_code == 422, response.text
        assert "architecture" in response.json()["detail"]
        async with factory() as session:
            assert (await session.execute(select(PalimpsestHubLayer))).scalars().all() == []
        assert not destination.exists(base_digest) and not destination.exists(layer_digest)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_explicit_admin_native_upload_publish_read_bundle_delete_uses_target(store, tmp_path, monkeypatch):
    engine, factory = await _prepared_hub(tmp_path, "admin-native.sqlite", store, monkeypatch)
    admin = {
        "project_id": "operator-home",
        "project_name": "Operator Home",
        "user_id": "real-admin",
        "token": "original-admin-token",
        "roles": ["admin"],
        "is_system_admin": True,
        "is_package_system_admin": True,
        "target_project_id": "selected-project",
        "target_project_name": "Selected Project",
        "package_actions": {
            "packages:inventory",
            "packages:read",
            "packages:write",
            "packages:delete",
            "system:manage",
        },
    }
    original = dict(admin)

    async def identity(request: Request):
        return {**admin, "user_id": request.headers.get("x-owner", admin["user_id"])}

    async def recheck(info):
        return info

    app.dependency_overrides[hub_api.get_package_manager_info] = identity
    monkeypatch.setattr(hub_api, "revalidate_package_admin", recheck)
    hidden = _put_blob(store, b"foreign private bytes")
    public = _put_blob(store, b"foreign published bytes")
    async with factory() as session:
        for digest, published in ((hidden, False), (public, True)):
            session.add(
                PalimpsestHubLayer(
                    blob_digest=digest,
                    size_bytes=store.size(digest),
                    media_type=MEDIA_TYPE_LAYER_SQUASHFS,
                    config_digest=_sha256(b"foreign config"),
                    name="foreign",
                    kind="squashfs",
                    config_json={},
                    project_id="foreign-project",
                    is_published=published,
                    created_by="foreign-owner",
                )
            )
        await session.commit()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            payload = b"native admin layer"
            started = await client.post("/v1/uploads", json={})
            assert started.status_code == 200, started.text
            upload_id = started.json()["session_id"]
            async with factory() as session:
                upload = await session.get(PalimpsestHubUpload, upload_id)
                assert (upload.project_id, upload.created_by) == ("selected-project", "real-admin")
            other_admin = {"X-Owner": "other-real-admin"}
            assert (await client.get(f"/v1/uploads/{upload_id}", headers=other_admin)).status_code == 404
            assert (await client.delete(f"/v1/uploads/{upload_id}", headers=other_admin)).status_code == 404
            appended = await client.patch(f"/v1/uploads/{upload_id}", content=payload, headers={"Upload-Offset": "0"})
            assert appended.status_code == 200, appended.text
            registered = await client.put(
                f"/v1/uploads/{upload_id}",
                headers={"Upload-Offset": str(len(payload))},
                json={"name": "admin-layer", "is_published": True},
            )
            assert registered.status_code == 200, registered.text
            digest = registered.json()["blob_digest"]
            detail = await client.get(f"/v1/layers/{digest}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["project_id"] == "selected-project"
            assert detail.json()["created_by"] == "real-admin" and detail.json()["is_published"] is True
            assert (await client.get(f"/v1/layers/{digest}/blob")).content == payload
            assert (await client.get(f"/v1/layers/{digest}/ancestors")).json()[0]["blob_digest"] == digest
            bundle = await client.post("/v1/bundles", json={"refs": [digest]})
            assert bundle.status_code == 200, bundle.text
            with tarfile.open(fileobj=io.BytesIO(bundle.content)) as archive:
                assert archive.extractfile(f"blobs/sha256/{digest[7:]}").read() == payload
            listed = (await client.get("/v1/layers")).json()
            assert hidden not in {row["blob_digest"] for row in listed}
            assert (await client.get(f"/v1/layers/{hidden}/blob")).status_code == 404
            assert (await client.post("/v1/bundles", json={"refs": [hidden]})).status_code == 404
            for foreign in (hidden, public):
                assert (await client.delete(f"/v1/layers/{foreign}")).status_code == 404
            rejected_publish = await _upload_arch_fixture(
                client, b"foreign private bytes", {"name": "foreign", "is_published": True}
            )
            assert rejected_publish.status_code == 404
            assert (await client.delete(f"/v1/layers/{digest}")).status_code == 204
            assert (await client.get(f"/v1/layers/{digest}")).status_code == 404
            async with factory() as session:
                assert (await session.execute(select(PalimpsestHubLayerAccess))).scalars().all() == []
                assert (await session.execute(select(PalimpsestHubUpload))).scalars().all() == []
        assert admin == original
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


@pytest.mark.asyncio
async def test_native_gates_do_not_promote_system_flag_or_ordinary_member_capabilities():
    raw_admin = {"project_id": "home", "user_id": "machine", "is_system_admin": True}
    for gate in (hub_api._legacy_writer, hub_api._legacy_inventory, hub_api._legacy_download):
        with pytest.raises(HTTPException) as denied:
            await gate(raw_admin)
        assert denied.value.status_code == 403
    inventory = {**raw_admin, "is_system_admin": False, "package_actions": {"packages:inventory"}}
    assert await hub_api._legacy_inventory(inventory) is inventory
    for gate in (hub_api._legacy_writer, hub_api._legacy_download):
        with pytest.raises(HTTPException) as denied:
            await gate(inventory)
        assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as denied:
        await finalize_upload(
            "a" * 32,
            HubLayerMeta(name="not-human-admin", is_published=True),
            Request({"type": "http", "method": "PUT", "path": "/", "headers": []}),
            raw_admin,
        )
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_me_preserves_original_identity_and_reports_explicit_admin_target(monkeypatch):
    original = {
        "project_id": "operator-home",
        "project_name": "Home",
        "user_id": "real-admin",
        "token": "never-return",
        "roles": ["admin"],
        "is_system_admin": True,
        "target_project_id": "selected-project",
    }
    snapshot = dict(original)

    async def manager(token_info):
        assert token_info is original
        return {
            **token_info,
            "is_package_system_admin": True,
            "target_project_name": "Selected",
            "package_actions": {
                "packages:inventory",
                "packages:read",
                "packages:write",
                "packages:delete",
                "system:manage",
            },
        }

    monkeypatch.setattr(hub_api, "get_package_manager_info", manager)
    result = await hub_api.get_hub_identity(original)
    assert result["project_id"] == "operator-home" and result["project_name"] == "Home"
    assert result["user_id"] == "real-admin" and result["roles"] == ["admin"]
    assert result["target_project_id"] == "selected-project" and result["target_project_name"] == "Selected"
    assert all(result["capabilities"].values()) and "token" not in result
    assert original == snapshot


@pytest.mark.asyncio
async def test_cross_target_image_export_rejected_without_calling_source_consumer(monkeypatch):
    async def unexpected(*args):
        pytest.fail("cross-target export reached the original-scope OpenStack consumer")

    monkeypatch.setattr(hub_api, "enqueue_image_export", unexpected)
    request = Request({"type": "http", "method": "POST", "path": "/", "headers": []})
    info = {"project_id": "source", "target_project_id": "target", "is_package_system_admin": True}
    with pytest.raises(HTTPException) as denied:
        await hub_api.create_image_export.__wrapped__(
            request,
            hub_api.HubImageExportRequest(image_id="11111111-1111-1111-1111-111111111111", disk_format="raw"),
            object(),
            info,
        )
    assert denied.value.status_code == 403 and info["project_id"] == "source"


@pytest.mark.asyncio
async def test_admin_export_ticket_revalidates_original_human_context_and_target(monkeypatch):
    export_id = UUID("33333333-3333-3333-3333-333333333333")
    digest = _sha256(b"export")
    captured = {}
    admin = {
        "project_id": "home",
        "target_project_id": "target",
        "user_id": "real-admin",
        "token": "original-human-token",
        "is_package_system_admin": True,
    }

    class TicketRedis:
        async def setex(self, key, ttl, payload):
            captured["payload"] = json.loads(payload)

        async def get(self, key):
            return json.dumps(captured["payload"])

    async def redis():
        return TicketRedis()

    async def export(project_id, requested_id):
        assert (project_id, requested_id) == ("target", str(export_id))
        return SimpleNamespace(id=str(export_id))

    async def revoked(context):
        assert context == {key: admin[key] for key in ("token", "user_id", "project_id", "target_project_id")}
        raise HTTPException(status_code=403, detail="Current human administrator required")

    monkeypatch.setattr(hub_api, "get_redis", redis)
    monkeypatch.setattr(hub_api, "get_project_export", export)
    monkeypatch.setattr(hub_api, "_store_or_503", lambda: object())
    monkeypatch.setattr(hub_api, "_complete_export_blob", lambda *_: (digest, 6, "x", "application/octet-stream"))
    monkeypatch.setattr(hub_api, "revalidate_package_admin", revoked)
    issued = await hub_api.create_image_export_download_token(export_id, Response(), admin)
    assert "original-human-token" not in json.dumps(issued)
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    with pytest.raises(HTTPException) as denied:
        await hub_api.download_image_export_with_token(export_id, request, "t" * 32)
    assert denied.value.status_code == 403

    async def current_admin(context):
        assert context["project_id"] == "home" and context["target_project_id"] == "target"
        assert context["token"] == "original-human-token"
        return {**context, "is_package_system_admin": True, "package_actions": {"packages:read"}}

    response = object()
    monkeypatch.setattr(hub_api, "revalidate_package_admin", current_admin)
    monkeypatch.setattr(hub_api, "_blob_response", lambda **kwargs: response)
    assert await hub_api.download_image_export_with_token(export_id, request, "t" * 32) is response
    captured["payload"]["admin_context"]["target_project_id"] = "foreign"
    with pytest.raises(HTTPException) as wrong_target:
        await hub_api.download_image_export_with_token(export_id, request, "t" * 32)
    assert wrong_target.value.status_code == 404
    # A legacy machine/admin flag is not the explicit human alternative.
    captured["payload"].pop("admin_context")
    captured["payload"]["is_system_admin"] = True

    def no_membership(user_id, project_id):
        assert (user_id, project_id) == ("real-admin", "target")
        raise HTTPException(status_code=403, detail="No current download membership")

    monkeypatch.setattr(hub_api, "validate_package_owner", no_membership)
    with pytest.raises(HTTPException) as denied:
        await hub_api.download_image_export_with_token(export_id, request, "t" * 32)
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_admin_upload_revoked_during_inspection_cannot_publish_cas(store, tmp_path, monkeypatch):
    engine, factory = await _prepared_hub(tmp_path, "revoked-upload.sqlite", store, monkeypatch)
    info = {
        "project_id": "home",
        "target_project_id": "target",
        "user_id": "real-admin",
        "token": "original-token",
        "is_package_system_admin": True,
    }
    payload = b"not published after revocation"
    digest = _sha256(payload)
    started = await start_upload(HubUploadStartRequest(), info)
    upload_id = started["session_id"]
    store.upload_path(upload_id).write_bytes(payload)
    async with factory() as session:
        upload = await session.get(PalimpsestHubUpload, upload_id)
        upload.received_bytes = len(payload)
        await session.commit()

    async def revoked(context):
        assert context == info
        raise HTTPException(status_code=403, detail="Administrator was revoked")

    monkeypatch.setattr(hub_api, "revalidate_package_admin", revoked)
    request = Request(
        {
            "type": "http",
            "method": "PUT",
            "path": "/",
            "headers": [(b"upload-offset", str(len(payload)).encode())],
        }
    )
    try:
        with pytest.raises(HTTPException) as denied:
            await finalize_upload(upload_id, HubLayerMeta(name="revoked", is_published=True), request, info)
        assert denied.value.status_code == 403
        assert not store.exists(digest) and store.upload_path(upload_id).read_bytes() == payload
        async with factory() as session:
            assert (await session.execute(select(PalimpsestHubLayer))).scalars().all() == []
            upload = await session.get(PalimpsestHubUpload, upload_id)
            assert upload.project_id == "target" and upload.created_by == "real-admin"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_admin_bundle_import_keeps_target_and_actual_creator(store, tmp_path, monkeypatch):
    chain = _chain(store)
    bundle = b"".join(iter_bundle_tar(store, [chain]))
    destination = LocalPathBlobStore(tmp_path / "admin-import")
    engine, factory = await _prepared_hub(tmp_path, "admin-import.sqlite", destination, monkeypatch)
    info = {
        "project_id": "home",
        "target_project_id": "target",
        "user_id": "real-admin",
        "token": "original-token",
        "is_package_system_admin": True,
        "package_actions": {"packages:write"},
    }

    async def identity():
        return info

    async def recheck(context):
        return context

    app.dependency_overrides[hub_api.get_package_manager_info] = identity
    monkeypatch.setattr(hub_api, "revalidate_package_admin", recheck)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/v1/bundles/import", files={"file": ("bundle.tar", bundle)})
            assert response.status_code == 200, response.text
            assert set(response.json()["imported"]) == {item.blob_digest for item in chain}
            async with factory() as session:
                rows = (await session.execute(select(PalimpsestHubLayer))).scalars().all()
                assert len(rows) == 3
                assert all(row.project_id == "target" and row.created_by == "real-admin" for row in rows)
                assert all(not row.is_published for row in rows)
                assert (await session.execute(select(PalimpsestHubLayerAccess))).scalars().all() == []
    finally:
        app.dependency_overrides.clear()
        await engine.dispose()


# ---- adapted port: same scenario, but our delete revalidates the original subject before the
# foreign-grant fence, so the synthetic caller needs a token and a fresh current authority ----


@pytest.mark.asyncio
async def test_rel312_adapted_delete_preserves_other_project_identical_layer(store, monkeypatch):
    system_admin = False  # system administrators deliberately bypass this fence (ARCHITECTURE.md)
    from palimpsest_hub.api import hub as hub_module
    from palimpsest_hub.api.hub import delete_hub_layer

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr("palimpsest_hub.api.hub.get_session_factory", lambda: factory)
    monkeypatch.setattr("palimpsest_hub.api.hub.get_blob_store", lambda: store)
    actions = {"packages:delete", "system:manage"} if system_admin else {"packages:delete"}
    owner = {
        "project_id": "project-a",
        "user_id": "user-a",
        "token": "original",
        "package_actions": actions,
        "is_package_system_admin": system_admin,
    }

    async def fresh(token_info=None, **_):
        return dict(owner)

    monkeypatch.setattr(hub_module, "validate_token", lambda token, project: dict(owner))
    monkeypatch.setattr(hub_module, "get_package_member_info", fresh)
    monkeypatch.setattr(hub_module, "revalidate_package_admin", fresh)
    try:
        payload = b"shared identical layer bytes"
        digest = _put_blob(store, payload)
        config = {
            "name": "shared",
            "kind": "squashfs",
            "blob_digest": digest,
            "arch": None,
            "parent_digest": None,
            "chain_id": None,
            "disk_format": None,
            "os_variant": None,
            "base_image_digest": None,
        }
        async with factory() as session:
            session.add(
                PalimpsestHubLayer(
                    blob_digest=digest,
                    blob_md5=None,
                    size_bytes=len(payload),
                    media_type=MEDIA_TYPE_LAYER_SQUASHFS,
                    config_digest=compute_config_digest(config),
                    name="shared",
                    kind="squashfs",
                    config_json=config,
                    project_id="project-a",
                    is_published=False,
                    created_by="user-a",
                )
            )
            session.add(PalimpsestHubLayerAccess(blob_digest=digest, project_id="project-b", created_by="user-b"))
            await session.commit()
        outcome = None
        try:
            await delete_hub_layer(digest, dict(owner))
        except HTTPException as error:
            outcome = error.status_code
        async with factory() as session:
            grant = await session.get(PalimpsestHubLayerAccess, (digest, "project-b"))
        # Project callers are refused with 409 and the other project's grant is kept.
        assert (outcome, grant is not None) == (409, True)
    finally:
        await engine.dispose()


def test_afterglow_contract_endpoints_and_admission_schemas_are_served_by_running_app():
    import re

    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema == app.openapi()
    document = (Path(__file__).resolve().parents[2] / "docs" / "afterglow-api-contract.md").read_text()
    endpoints = re.findall(r"\| (GET|POST|PUT|DELETE) \| `(/v1/[^`]+)` \|", document)
    assert len(endpoints) >= 20
    for method, path in endpoints:
        assert method.lower() in schema["paths"][path], (method, path)
    assert schema["components"]["securitySchemes"]["KeystoneToken"]["name"] == "X-Auth-Token"
    for path in ("/v1/me", "/v1/instances", "/v1/instances/{instance_id}/resume"):
        operation = schema["paths"][path]["get" if path == "/v1/me" else "post"]
        assert any("KeystoneToken" in item for item in operation["security"])
        assert {item["name"] for item in operation["parameters"]} >= {"X-Auth-Token", "X-Project-Id"}
    for path, fields in (
        ("/v1/git-builds", {"request_id", "name", "repo_url", "revision", "os_family", "os_version"}),
        ("/v1/registry-imports", {"request_id", "name", "reference", "os_family", "os_version"}),
        ("/v1/dockerfile-builds", {"request_id", "name", "dockerfile", "os_family", "os_version"}),
    ):
        operation = schema["paths"][path]["post"]
        body = operation["requestBody"]
        assert body["required"] is True
        assert set(body["content"]["application/json"]["schema"]["required"]) >= fields
        assert "202" in operation["responses"]
    context = schema["paths"]["/v1/build-contexts"]["post"]["requestBody"]["content"]
    assert context["application/x-tar"]["schema"]["format"] == "binary"
