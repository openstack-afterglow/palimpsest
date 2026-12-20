"""Secure local OCI-layout to private source-CAS contracts."""

from __future__ import annotations

import gzip
import hashlib
import json
import multiprocessing
import os
import shutil
import socket
import stat
import sys
import tarfile
import tempfile
import threading
from pathlib import Path

import pytest

import palimpsest_local.oci_materializer as oci_materializer
import palimpsest_local.oci_source as oci_source
from palimpsest_local.errors import ArtifactValidationError
from palimpsest_local.oci_image import OCIImageRef
from palimpsest_local.oci_provenance import (
    DOCKER_IMAGE_CONFIG_MEDIA_TYPE,
    DOCKER_IMAGE_MANIFEST_MEDIA_TYPE,
    DOCKER_LAYER_GZIP_MEDIA_TYPE,
    OCI_IMAGE_CONFIG_MEDIA_TYPE,
    OCI_IMAGE_INDEX_MEDIA_TYPE,
    OCI_IMAGE_MANIFEST_MEDIA_TYPE,
    OCI_LAYER_GZIP_MEDIA_TYPE,
    Descriptor,
    canonical_json_bytes,
)
from palimpsest_local.oci_source import (
    LocalArchiveSource,
    LocalLayoutSource,
    SnapshotCheckpoint,
    SnapshotStage,
    SnapshottedOCIArchive,
    SnapshottedOCIImage,
    SourceCAS,
)
from palimpsest_local.oci_store import DerivedLayerReceipt, MaterializationResult


def _ref(digest: str | None = None) -> OCIImageRef:
    suffix = f"@{digest}" if digest is not None else ":stable"
    return OCIImageRef(
        registry="registry.example.com",
        repository="team/app",
        requested_reference=f"registry.example.com/team/app{suffix}",
    )


class Layout:
    def __init__(self, root: Path):
        self.root = root
        self.blobs = root / "blobs" / "sha256"
        self.blobs.mkdir(parents=True)
        (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")

    def add(self, value: object, media_type: str) -> Descriptor:
        payload = value if isinstance(value, bytes) else json.dumps(value, separators=(",", ":")).encode()
        digest = f"sha256:{hashlib.sha256(payload).hexdigest()}"
        (self.blobs / digest.split(":", 1)[1]).write_bytes(payload)
        return Descriptor(media_type=media_type, digest=digest, size=len(payload))

    def top(self, descriptor: Descriptor, *, duplicates: int = 1) -> None:
        (self.root / "index.json").write_text(
            json.dumps(
                {
                    "schemaVersion": 2,
                    "mediaType": OCI_IMAGE_INDEX_MEDIA_TYPE,
                    "manifests": [descriptor.to_dict() for _ in range(duplicates)],
                },
                separators=(",", ":"),
            ),
            encoding="utf-8",
        )

    def source(self, descriptor: Descriptor, checkpoint=None) -> LocalLayoutSource:
        uri = f"oci-layout://{self.root}@{descriptor.digest}"
        if checkpoint is None:
            return LocalLayoutSource.parse(uri)
        return LocalLayoutSource.parse(uri, checkpoint=checkpoint)


def _direct_layout(
    root: Path,
    *,
    layer_payloads: tuple[bytes, ...] = (b"layer",),
    repeated: bool = False,
    docker: bool = False,
    process_config: dict[str, object] | None = None,
) -> tuple[Layout, Descriptor, Descriptor, tuple[Descriptor, ...]]:
    layout = Layout(root)
    layer_media_type = DOCKER_LAYER_GZIP_MEDIA_TYPE if docker else OCI_LAYER_GZIP_MEDIA_TYPE
    config_media_type = DOCKER_IMAGE_CONFIG_MEDIA_TYPE if docker else OCI_IMAGE_CONFIG_MEDIA_TYPE
    manifest_media_type = DOCKER_IMAGE_MANIFEST_MEDIA_TYPE if docker else OCI_IMAGE_MANIFEST_MEDIA_TYPE
    layers = tuple(layout.add(payload, layer_media_type) for payload in layer_payloads)
    if repeated:
        layers = (layers[0], layers[0])
    diff_ids = [f"sha256:{index + 1:064x}" for index in range(len(layers))]
    config_document: dict[str, object] = {
        "architecture": "amd64",
        "os": "linux",
        "rootfs": {"type": "layers", "diff_ids": diff_ids},
    }
    if process_config is not None:
        config_document["config"] = process_config
    config = layout.add(config_document, config_media_type)
    manifest = layout.add(
        {
            "schemaVersion": 2,
            "mediaType": manifest_media_type,
            "config": config.to_dict(),
            "layers": [layer.to_dict() for layer in layers],
        },
        manifest_media_type,
    )
    layout.top(manifest)
    return layout, manifest, config, layers


def _index_layout(root: Path) -> tuple[Layout, Descriptor, Descriptor, Descriptor, Descriptor]:
    layout, amd_manifest, amd_config, layers = _direct_layout(root)
    arm_config = layout.add(
        {
            "architecture": "arm64",
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "a" * 64]},
        },
        OCI_IMAGE_CONFIG_MEDIA_TYPE,
    )
    missing_arm_manifest = Descriptor(
        media_type=OCI_IMAGE_MANIFEST_MEDIA_TYPE,
        digest="sha256:" + "e" * 64,
        size=123,
    )
    index = layout.add(
        {
            "schemaVersion": 2,
            "mediaType": OCI_IMAGE_INDEX_MEDIA_TYPE,
            "manifests": [
                {
                    **missing_arm_manifest.to_dict(),
                    "platform": {"os": "linux", "architecture": "arm64"},
                },
                {**amd_manifest.to_dict(), "platform": {"os": "linux", "architecture": "amd64"}},
            ],
        },
        OCI_IMAGE_INDEX_MEDIA_TYPE,
    )
    layout.top(index)
    # The unused config is present only to prove that a nonselected graph is
    # irrelevant; its manifest blob is intentionally absent.
    assert (layout.blobs / arm_config.digest.split(":", 1)[1]).is_file()
    return layout, index, amd_manifest, amd_config, layers[0]


def _top_index_layout(root: Path) -> tuple[Layout, Descriptor, Descriptor, Descriptor, Descriptor]:
    layout, index, manifest, config, layer = _index_layout(root)
    # Preserve noncanonical bytes, with no digest-named blob for this top index.
    payload = b"\n" + (layout.blobs / index.digest.removeprefix("sha256:")).read_bytes() + b"\n"
    (layout.root / "index.json").write_bytes(payload)
    top_index = Descriptor(
        media_type=OCI_IMAGE_INDEX_MEDIA_TYPE,
        digest=f"sha256:{hashlib.sha256(payload).hexdigest()}",
        size=len(payload),
    )
    return layout, top_index, manifest, config, layer


def _cas(tmp_path: Path) -> SourceCAS:
    return SourceCAS(tmp_path / "source-cas")


def _target(cas_root: Path, descriptor: Descriptor) -> Path:
    return cas_root / "blobs" / "sha256" / descriptor.digest.split(":", 1)[1]


def _write_oci_archive(layout: Path, archive: Path) -> None:
    with tarfile.open(archive, "w") as stream:
        for source in sorted(path for path in layout.rglob("*") if path.is_file()):
            stream.add(source, arcname=source.relative_to(layout), recursive=False)


def _derived_result(image, ordinal: int) -> MaterializationResult:
    def digest(label: str) -> str:
        return f"sha256:{hashlib.sha256(label.encode()).hexdigest()}"

    return MaterializationResult(
        receipt=DerivedLayerReceipt(
            store_id="oci-store-v1:" + "1" * 64,
            occurrence_digest=digest(f"occurrence-{ordinal}"),
            record_digest=digest(f"record-{ordinal}"),
            key_digest=digest(f"key-{ordinal}"),
            source_snapshot_binding_digest=image.binding_digest,
            source_image_digest=image.image.digest,
            ordinal=ordinal,
            image_digest=digest(f"image-{ordinal}"),
            image_size=(ordinal + 1) * 512,
        ),
        cache_result="cold_miss",
    )


def test_open_existing_reuses_identity_without_mutation(tmp_path: Path) -> None:
    root = tmp_path / "source-cas"
    created = SourceCAS(root)
    before = sorted(path.relative_to(root) for path in root.rglob("*"))

    reopened = SourceCAS.open_existing(root, expected_cas_id=created.identity)

    assert reopened.identity == created.identity
    assert sorted(path.relative_to(root) for path in root.rglob("*")) == before


def test_open_existing_missing_root_or_child_never_creates_it(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    with pytest.raises(ArtifactValidationError):
        SourceCAS.open_existing(missing, expected_cas_id="source-cas-v1:" + "0" * 64)
    assert not missing.exists()

    root = tmp_path / "source-cas"
    created = SourceCAS(root)
    shutil.rmtree(root / "locks")
    with pytest.raises(ArtifactValidationError):
        SourceCAS.open_existing(root, expected_cas_id=created.identity)
    assert not (root / "locks").exists()


def test_open_existing_rejects_identity_mismatch(tmp_path: Path) -> None:
    root = tmp_path / "source-cas"
    SourceCAS(root)

    with pytest.raises(ArtifactValidationError, match="identity does not match"):
        SourceCAS.open_existing(root, expected_cas_id="source-cas-v1:" + "0" * 64)


def _process_snapshot_worker(uri: str, cas_root: str, barrier, results) -> None:
    source = LocalLayoutSource.parse(uri)

    def checkpoint(item: SnapshotCheckpoint) -> None:
        if item.stage is SnapshotStage.AFTER_TEMP_FSYNC and item.digest == source.root_digest:
            barrier.wait(timeout=10)

    source = LocalLayoutSource.parse(uri, checkpoint=checkpoint)
    try:
        result = source.snapshot(_ref(), SourceCAS(Path(cas_root)))
        results.put(("ok", result.binding_digest))
    except BaseException as exc:  # pragma: no cover - asserted in parent
        results.put(("error", f"{type(exc).__name__}: {exc}"))


def test_direct_layout_snapshots_complete_graph_without_paths(tmp_path: Path) -> None:
    layout, manifest, config, layers = _direct_layout(tmp_path / "layout")
    cas = _cas(tmp_path)

    result = layout.source(manifest).snapshot(_ref(manifest.digest), cas)

    assert result.image.index_descriptor is None
    assert result.root == result.manifest
    assert result.manifest.descriptor == manifest
    assert result.config.descriptor == config
    assert tuple(item.descriptor for item in result.layers) == layers
    assert result.binding_digest.startswith("sha256:")
    serialized = json.dumps(result.to_dict(), sort_keys=True)
    assert os.fspath(layout.root) not in serialized
    assert os.fspath(tmp_path / "source-cas") not in serialized
    assert os.fspath(layout.root) not in repr(result)
    cas.verify_image(result)


def test_linux_args_escaped_boolean_preserves_process_and_raw_source_bindings(tmp_path: Path) -> None:
    base_process: dict[str, object] = {
        "Entrypoint": ["/usr/bin/demo", '"pre-escaped"'],
        "Cmd": ["two words", "$HOME; literal", ""],
        "Env": ["MODE=literal"],
        "WorkingDir": "/work",
        "User": "101:202",
        "StopSignal": "SIGUSR1",
    }
    cas_root = tmp_path / "source-cas"
    cas = SourceCAS(cas_root)
    snapshots = {}

    for args_escaped in (False, True):
        layout, manifest, config, _layers = _direct_layout(
            tmp_path / f"layout-{str(args_escaped).lower()}",
            docker=True,
            process_config={**base_process, "ArgsEscaped": args_escaped},
        )
        raw_config = (layout.blobs / config.digest.removeprefix("sha256:")).read_bytes()

        snapshot = layout.source(manifest).snapshot(_ref(manifest.digest), cas)
        snapshots[args_escaped] = snapshot

        assert snapshot.config.descriptor == config
        assert config.digest == f"sha256:{hashlib.sha256(raw_config).hexdigest()}"
        assert _target(cas_root, config).read_bytes() == raw_config
        binding_members = {
            "cas_id": snapshot.cas_id,
            "config": config.to_dict(),
            "domain": "palimpsest.source-snapshot.v1",
            "image_digest": snapshot.image.digest,
            "layers": [item.descriptor.to_dict() for item in snapshot.layers],
            "manifest": snapshot.manifest.descriptor.to_dict(),
            "root": snapshot.root.descriptor.to_dict(),
        }
        expected_binding = f"sha256:{hashlib.sha256(canonical_json_bytes(binding_members)).hexdigest()}"
        assert snapshot.binding_digest == expected_binding
        cas.verify_image(snapshot)

    false_snapshot = snapshots[False]
    true_snapshot = snapshots[True]
    expected_argv = ("/usr/bin/demo", '"pre-escaped"', "two words", "$HOME; literal", "")
    assert false_snapshot.image.config.process == true_snapshot.image.config.process
    assert false_snapshot.image.config.process.argv == expected_argv
    assert false_snapshot.config.descriptor != true_snapshot.config.descriptor
    assert false_snapshot.binding_digest != true_snapshot.binding_digest


@pytest.mark.parametrize(
    ("platform_os", "platform_architecture"),
    [("windows", "amd64"), ("linux", "arm64")],
)
def test_index_rejects_unsupported_platform_before_reading_its_process_config(
    tmp_path: Path,
    platform_os: str,
    platform_architecture: str,
) -> None:
    layout = Layout(tmp_path / "layout")
    hostile_config = layout.add(
        {
            "architecture": platform_architecture,
            "os": platform_os,
            "config": {"ArgsEscaped": {"not": "a boolean"}},
            "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "1" * 64]},
        },
        OCI_IMAGE_CONFIG_MEDIA_TYPE,
    )
    layer = layout.add(b"layer", OCI_LAYER_GZIP_MEDIA_TYPE)
    unsupported_manifest = layout.add(
        {
            "schemaVersion": 2,
            "mediaType": OCI_IMAGE_MANIFEST_MEDIA_TYPE,
            "config": hostile_config.to_dict(),
            "layers": [layer.to_dict()],
        },
        OCI_IMAGE_MANIFEST_MEDIA_TYPE,
    )
    index = layout.add(
        {
            "schemaVersion": 2,
            "mediaType": OCI_IMAGE_INDEX_MEDIA_TYPE,
            "manifests": [
                {
                    **unsupported_manifest.to_dict(),
                    "platform": {"os": platform_os, "architecture": platform_architecture},
                }
            ],
        },
        OCI_IMAGE_INDEX_MEDIA_TYPE,
    )
    layout.top(index)
    cas_root = tmp_path / "source-cas"

    with pytest.raises(ArtifactValidationError, match="no exact linux/amd64 manifest"):
        layout.source(index).snapshot(_ref(index.digest), SourceCAS(cas_root))

    assert not _target(cas_root, unsupported_manifest).exists()
    assert not _target(cas_root, hostile_config).exists()
    assert not _target(cas_root, layer).exists()


@pytest.mark.parametrize("archive_input", [False, True])
@pytest.mark.parametrize("indexed", [False, True])
def test_local_auto_selection_pins_the_unique_root_in_verified_snapshot(tmp_path, archive_input, indexed):
    if indexed:
        layout, root, manifest, _config, _layer = _index_layout(tmp_path / "layout")
    else:
        layout, root, _config, _layers = _direct_layout(tmp_path / "layout")
        manifest = root
    if archive_input:
        archive = tmp_path / "image.tar"
        _write_oci_archive(layout.root, archive)
        before = archive.read_bytes()
        source = LocalArchiveSource(archive)
    else:
        source = LocalLayoutSource(layout.root)
    cas = _cas(tmp_path)
    result = source.snapshot(None, cas)
    explicit = (
        LocalArchiveSource(archive, root.digest) if archive_input else LocalLayoutSource(layout.root, root.digest)
    ).snapshot(None, cas)
    assert result.root.descriptor == root
    assert result.manifest.descriptor == manifest
    assert result.image.reference.requested_reference.endswith("@" + root.digest)
    assert result.binding_digest == explicit.binding_digest
    assert source.root_digest is None  # discovery is a snapshot, not mutable request state
    cas.verify_image(result)
    if archive_input:
        assert archive.read_bytes() == before


@pytest.mark.parametrize("archive_input", [False, True])
@pytest.mark.parametrize("entries", ["empty", "duplicate", "different", "unsupported", "embedded"])
def test_local_auto_selection_rejects_ambiguous_or_unsupported_roots_before_import(tmp_path, archive_input, entries):
    layout, root, _config, _layers = _direct_layout(tmp_path / "layout")
    other = {**root.to_dict(), "digest": "sha256:" + "f" * 64}
    manifests = {
        "empty": [],
        "duplicate": [root.to_dict(), root.to_dict()],
        "different": [root.to_dict(), other],
        "unsupported": [{**root.to_dict(), "mediaType": "application/octet-stream"}],
        "embedded": [{**root.to_dict(), "data": "not-a-blob"}],
    }[entries]
    (layout.root / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": manifests}))
    if archive_input:
        archive = tmp_path / "image.tar"
        _write_oci_archive(layout.root, archive)
        source = LocalArchiveSource(archive)
    else:
        source = LocalLayoutSource(layout.root)
    cas = _cas(tmp_path)
    with pytest.raises(ArtifactValidationError):
        source.snapshot(None, cas)
    assert list((tmp_path / "source-cas" / "blobs" / "sha256").iterdir()) == []


def test_explicit_pin_still_selects_one_root_from_ambiguous_layout(tmp_path):
    layout, root, _config, _layers = _direct_layout(tmp_path / "layout")
    other = {**root.to_dict(), "digest": "sha256:" + "f" * 64}
    (layout.root / "index.json").write_text(json.dumps({"schemaVersion": 2, "manifests": [other, root.to_dict()]}))
    result = LocalLayoutSource(layout.root, root.digest).snapshot(None, _cas(tmp_path))
    assert result.root.descriptor == root


def test_auto_selected_root_is_content_verified_not_just_index_metadata(tmp_path):
    layout, root, _config, _layers = _direct_layout(tmp_path / "layout")
    blob = layout.blobs / root.digest.removeprefix("sha256:")
    blob.write_bytes(b"x" * root.size)
    with pytest.raises(ArtifactValidationError):
        LocalLayoutSource(layout.root).snapshot(None, _cas(tmp_path))


def test_index_snapshots_only_selected_platform_graph(tmp_path: Path) -> None:
    layout, index, manifest, config, layer = _index_layout(tmp_path / "layout")

    result = layout.source(index).snapshot(_ref(index.digest), _cas(tmp_path))

    assert result.image.index_descriptor == index
    assert result.root.descriptor == index
    assert result.manifest.descriptor == manifest
    assert result.config.descriptor == config
    assert tuple(item.descriptor for item in result.layers) == (layer,)


@pytest.mark.parametrize("explicit_reference", [False, True])
def test_explicit_top_index_pin_preserves_exact_root_and_selected_platform(
    tmp_path: Path, explicit_reference: bool
) -> None:
    layout, root, manifest, config, layer = _top_index_layout(tmp_path / "layout")
    payload = (layout.root / "index.json").read_bytes()
    assert not (layout.blobs / root.digest.removeprefix("sha256:")).exists()
    cas = _cas(tmp_path)
    reference = _ref(root.digest) if explicit_reference else None

    result = layout.source(root).snapshot(reference, cas)

    assert result.root.descriptor == root
    assert result.image.index_descriptor == root
    assert result.manifest.descriptor == result.image.manifest_descriptor == manifest
    assert result.manifest.descriptor.digest != root.digest
    assert result.image.platform.os == "linux"
    assert result.image.platform.architecture == "amd64"
    assert result.config.descriptor == config
    assert tuple(item.descriptor for item in result.layers) == (layer,)
    assert result.image.reference.requested_reference.endswith("@" + root.digest)
    assert result.to_dict()["root"]["descriptor"] == root.to_dict()
    assert cas.read_metadata(result.root) == payload
    assert _target(tmp_path / "source-cas", root).read_bytes() == payload
    cas.verify_image(result)

    # Having a top-index digest does not turn ambiguous automatic intake into a guess.
    with pytest.raises(ArtifactValidationError, match="exactly one descriptor"):
        LocalLayoutSource(layout.root).snapshot(None, cas)


def test_explicit_top_index_pin_accepts_absent_media_type_without_rewriting(tmp_path: Path) -> None:
    layout, _root, manifest, _config, _layer = _top_index_layout(tmp_path / "layout")
    index_path = layout.root / "index.json"
    document = json.loads(index_path.read_bytes())
    document.pop("mediaType")
    payload = b"\n" + json.dumps(document, indent=2).encode() + b"\n"
    index_path.write_bytes(payload)
    root = Descriptor(
        media_type=OCI_IMAGE_INDEX_MEDIA_TYPE, digest=f"sha256:{hashlib.sha256(payload).hexdigest()}", size=len(payload)
    )
    cas = _cas(tmp_path)
    result = layout.source(root).snapshot(None, cas)
    assert result.root.descriptor == result.image.index_descriptor == root
    assert result.manifest.descriptor == manifest
    assert result.manifest.descriptor.digest != root.digest
    assert index_path.read_bytes() == cas.read_metadata(result.root) == payload
    assert _target(tmp_path / "source-cas", root).read_bytes() == payload
    cas.verify_image(result)


@pytest.mark.parametrize("wrong_pin", ["undeclared-index", "unknown"])
def test_explicit_top_index_wrong_pin_is_rejected_without_import(tmp_path: Path, wrong_pin: str) -> None:
    layout, root, _manifest, _config, _layer = _top_index_layout(tmp_path / "layout")
    compact_payload = (layout.root / "index.json").read_bytes().strip()
    undeclared_digest = f"sha256:{hashlib.sha256(compact_payload).hexdigest()}"
    assert (layout.blobs / undeclared_digest.removeprefix("sha256:")).exists()
    digest = undeclared_digest if wrong_pin == "undeclared-index" else "sha256:" + "f" * 64
    assert digest != root.digest
    cas = _cas(tmp_path)

    with pytest.raises(ArtifactValidationError, match="pinned root descriptor exactly once"):
        LocalLayoutSource(layout.root, digest).snapshot(_ref(digest), cas)

    assert list((tmp_path / "source-cas" / "blobs" / "sha256").iterdir()) == []


@pytest.mark.parametrize("mutation", ["rewrite-before-import", "rewrite", "replace", "symlink", "hardlink"])
def test_explicit_top_index_is_securely_reimported_from_pinned_layout(tmp_path: Path, mutation: str) -> None:
    layout, root, _manifest, _config, _layer = _top_index_layout(tmp_path / "layout")
    index_path = layout.root / "index.json"
    payload = index_path.read_bytes()
    changed = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal changed
        before_import = (
            item.stage is SnapshotStage.AFTER_COMPONENT_OPEN
            and item.component == "sha256"
            and mutation == "rewrite-before-import"
        )
        during_import = item.stage is SnapshotStage.AFTER_COPY_CHUNK and item.digest == root.digest
        if changed or not (before_import or during_import):
            return
        changed = True
        if mutation in {"rewrite-before-import", "rewrite"}:
            index_path.write_bytes(b"x" * len(payload))
        elif mutation == "replace":
            replacement = layout.root / "replacement.json"
            replacement.write_bytes(payload)
            replacement.replace(index_path)
        elif mutation == "symlink":
            moved = layout.root / "moved-index.json"
            index_path.rename(moved)
            index_path.symlink_to(moved)
        else:
            os.link(index_path, layout.root / "linked-index.json")

    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="changed|verification"):
        layout.source(root, checkpoint).snapshot(_ref(root.digest), SourceCAS(cas_root))

    assert changed
    assert list((cas_root / "blobs" / "sha256").iterdir()) == []


@pytest.mark.parametrize("docker,layer_count", [(True, 1), (False, 128)])
def test_docker_v2_and_maximum_layer_graphs_close_in_source_cas(tmp_path: Path, docker: bool, layer_count: int) -> None:
    payloads = tuple(f"layer-{index}".encode() for index in range(layer_count))
    layout, manifest, _, layers = _direct_layout(
        tmp_path / "layout",
        layer_payloads=payloads,
        docker=docker,
    )
    cas = _cas(tmp_path)

    result = layout.source(manifest).snapshot(_ref(), cas)

    assert tuple(item.descriptor for item in result.layers) == layers
    cas.verify_image(result)


def test_repeated_layer_occurrence_uses_one_physical_cas_blob(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout", repeated=True)
    promoted: list[str] = []

    def checkpoint(item: SnapshotCheckpoint) -> None:
        if item.stage is SnapshotStage.AFTER_PROMOTE and item.digest is not None:
            promoted.append(item.digest)

    result = layout.source(manifest, checkpoint).snapshot(_ref(), _cas(tmp_path))

    assert len(result.layers) == 2
    assert result.layers[0] == result.layers[1]
    assert [item.descriptor for item in result.layers] == [layers[0], layers[0]]
    assert promoted.count(layers[0].digest) == 1


@pytest.mark.parametrize(
    "value",
    [
        "layout@sha256:" + "a" * 64,
        "oci-layout://relative@sha256:" + "a" * 64,
        "oci-layout:///tmp/layout",
        "oci-layout:///tmp/layout@sha256:ABC",
        "oci-layout:///tmp/layout@sha256:" + "a" * 64 + "?x=1",
        "oci-layout:///tmp/layout@sha256:" + "a" * 64 + "#fragment",
        "oci-layout:///tmp/layout\x00x@sha256:" + "a" * 64,
    ],
)
def test_local_layout_uri_rejects_unsafe_or_unpinned_values(value: str) -> None:
    with pytest.raises(ArtifactValidationError):
        LocalLayoutSource.parse(value)


def test_local_layout_uri_uses_last_at_as_pin_delimiter(tmp_path: Path) -> None:
    root = tmp_path / "layout@version"
    layout, manifest, _, _ = _direct_layout(root)
    source = LocalLayoutSource.parse(f"oci-layout://{root}@{manifest.digest}")
    assert source.layout == root
    assert source.snapshot(_ref(), _cas(tmp_path)).manifest.descriptor == manifest


def test_forced_component_fallback_matches_secure_source_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    monkeypatch.setattr(oci_source, "_openat2_directory", lambda _root_fd, _relative: None)

    result = layout.source(manifest).snapshot(_ref(), _cas(tmp_path))

    assert result.manifest.descriptor == manifest


@pytest.mark.skipif(sys.platform != "linux", reason="Linux openat2 fast path")
def test_linux_openat2_and_forced_fallback_select_same_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    root_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        probe = oci_source._openat2_directory(root_fd, os.fspath(layout.root).lstrip("/"))
    finally:
        os.close(root_fd)
    if probe is None:
        pytest.skip("kernel does not expose openat2")
    os.close(probe)

    fast = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "fast-cas"))
    monkeypatch.setattr(oci_source, "_openat2_directory", lambda _root_fd, _relative: None)
    fallback = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "fallback-cas"))

    assert fast.image.digest == fallback.image.digest
    assert tuple(item.descriptor for item in fast.layers) == tuple(item.descriptor for item in fallback.layers)


def test_layout_marker_and_top_index_are_strict_and_root_is_unique(tmp_path: Path) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    cas = _cas(tmp_path)
    (layout.root / "oci-layout").write_text('{"imageLayoutVersion":"0.9.0"}', encoding="utf-8")
    with pytest.raises(ArtifactValidationError, match="layout version"):
        layout.source(manifest).snapshot(_ref(), cas)

    (layout.root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")
    layout.top(manifest, duplicates=2)
    with pytest.raises(ArtifactValidationError, match="exactly once"):
        layout.source(manifest).snapshot(_ref(), cas)
    layout.top(manifest, duplicates=0)
    with pytest.raises(ArtifactValidationError, match="exactly once"):
        layout.source(manifest).snapshot(_ref(), cas)


def test_malformed_nonselected_top_descriptor_and_wrong_top_media_type_are_rejected(tmp_path: Path) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    top_path = layout.root / "index.json"
    top = json.loads(top_path.read_bytes())
    top["manifests"].append({"digest": "sha256:" + "e" * 64})
    top_path.write_text(json.dumps(top), encoding="utf-8")
    with pytest.raises(ArtifactValidationError, match=r"manifests\[1\] is malformed"):
        layout.source(manifest).snapshot(_ref(), _cas(tmp_path))

    top["manifests"].pop()
    top["mediaType"] = "application/example.index"
    top_path.write_text(json.dumps(top), encoding="utf-8")
    with pytest.raises(ArtifactValidationError, match="unsupported mediaType"):
        layout.source(manifest).snapshot(_ref(), _cas(tmp_path))


def test_source_cas_rejects_symlinked_ancestor(tmp_path: Path) -> None:
    real_parent = tmp_path / "real-parent"
    real_parent.mkdir()
    alias = tmp_path / "alias-parent"
    alias.symlink_to(real_parent, target_is_directory=True)

    with pytest.raises(ArtifactValidationError, match="securely open"):
        SourceCAS(alias / "cas")
    assert list(real_parent.iterdir()) == []


def test_component_checkpoint_exception_closes_opened_fd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parent = tmp_path / "parent"
    child = parent / "child"
    child.mkdir(parents=True)
    parent_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    real_open = oci_source.os.open
    opened_child_fd: int | None = None

    def recording_open(path, flags, *args, **kwargs):
        nonlocal opened_child_fd
        result = real_open(path, flags, *args, **kwargs)
        if path == "child":
            opened_child_fd = result
        return result

    def fail_checkpoint(_item: SnapshotCheckpoint) -> None:
        raise RuntimeError("checkpoint failure")

    monkeypatch.setattr(oci_source.os, "open", recording_open)
    try:
        with pytest.raises(RuntimeError, match="checkpoint failure"):
            oci_source._open_child_directory(parent_fd, "child", fail_checkpoint)
    finally:
        os.close(parent_fd)
    assert opened_child_fd is not None
    with pytest.raises(OSError):
        os.fstat(opened_child_fd)


@pytest.mark.parametrize(
    "target",
    ["layout", "oci-layout", "index.json", "blobs", "sha256", "root-blob", "config", "layer"],
)
def test_layout_and_every_fixed_component_reject_symlinks(tmp_path: Path, target: str) -> None:
    real = tmp_path / "real"
    layout, manifest, config, layers = _direct_layout(real)
    external = tmp_path / "external"
    external.mkdir()
    source_root = layout.root
    if target == "layout":
        alias = tmp_path / "layout-link"
        alias.symlink_to(layout.root, target_is_directory=True)
        source_root = alias
    elif target in {"oci-layout", "index.json"}:
        original = layout.root / target
        moved = external / target
        original.rename(moved)
        original.symlink_to(moved)
    elif target == "blobs":
        original = layout.root / "blobs"
        moved = external / "blobs"
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
    elif target == "sha256":
        original = layout.root / "blobs" / "sha256"
        moved = external / "sha256"
        original.rename(moved)
        original.symlink_to(moved, target_is_directory=True)
    else:
        descriptor = {"root-blob": manifest, "config": config, "layer": layers[0]}[target]
        original = layout.blobs / descriptor.digest.split(":", 1)[1]
        moved = external / original.name
        original.rename(moved)
        original.symlink_to(moved)
    source = LocalLayoutSource(layout=source_root, root_digest=manifest.digest)

    with pytest.raises(ArtifactValidationError):
        source.snapshot(_ref(), _cas(tmp_path))


def test_fifo_blob_is_rejected_without_blocking(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer_path = layout.blobs / layers[0].digest.split(":", 1)[1]
    layer_path.unlink()
    os.mkfifo(layer_path)

    with pytest.raises(ArtifactValidationError, match="unsafe|securely open"):
        layout.source(manifest).snapshot(_ref(), _cas(tmp_path))


def test_fifo_leaf_open_uses_nonblocking_nofollow_flags(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer_name = layers[0].digest.split(":", 1)[1]
    layer_path = layout.blobs / layer_name
    layer_path.unlink()
    os.mkfifo(layer_path)
    real_open = oci_source.os.open
    observed: list[int] = []

    def recording_open(path, flags, *args, **kwargs):
        if path == layer_name:
            observed.append(flags)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(oci_source.os, "open", recording_open)
    with pytest.raises(ArtifactValidationError):
        layout.source(manifest).snapshot(_ref(), _cas(tmp_path))
    assert observed
    required = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC
    assert observed[0] & required == required


def test_injected_device_fd_is_rejected_by_leaf_fstat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer_name = layers[0].digest.split(":", 1)[1]
    real_open = oci_source.os.open
    device_fd = real_open("/dev/null", os.O_RDONLY | os.O_CLOEXEC)
    injected = False

    def device_open(path, flags, *args, **kwargs):
        nonlocal injected
        if path == layer_name and not injected:
            injected = True
            return os.dup(device_fd)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(oci_source.os, "open", device_open)
    try:
        with pytest.raises(ArtifactValidationError, match="unsafe"):
            layout.source(manifest).snapshot(_ref(), _cas(tmp_path))
    finally:
        os.close(device_fd)
    assert injected is True


def test_unix_socket_blob_is_rejected_as_nonregular(tmp_path: Path) -> None:
    short_root = Path(tempfile.mkdtemp(dir="/tmp", prefix="oci-")).resolve()
    try:
        layout, manifest, _, layers = _direct_layout(short_root)
        layer_path = layout.blobs / layers[0].digest.split(":", 1)[1]
        layer_path.unlink()
        listener = socket.socket(socket.AF_UNIX)
        try:
            listener.bind(os.fspath(layer_path))
            with pytest.raises(ArtifactValidationError, match="unsafe|securely open"):
                layout.source(manifest).snapshot(_ref(), _cas(tmp_path))
        finally:
            listener.close()
    finally:
        shutil.rmtree(short_root, ignore_errors=True)


@pytest.mark.parametrize("mutation", ["rewrite", "truncate", "grow", "chmod"])
def test_same_inode_mutation_during_copy_fails_without_publishing_layer(tmp_path: Path, mutation: str) -> None:
    payload = b"a" * (1024 * 1024 + 17)
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout", layer_payloads=(payload,))
    layer = layers[0]
    layer_path = layout.blobs / layer.digest.split(":", 1)[1]
    changed = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal changed
        if changed or item.stage is not SnapshotStage.AFTER_COPY_CHUNK or item.digest != layer.digest:
            return
        changed = True
        if mutation == "rewrite":
            layer_path.write_bytes(b"b" * len(payload))
        elif mutation == "truncate":
            layer_path.write_bytes(b"a")
        elif mutation == "grow":
            layer_path.write_bytes(payload + b"more")
        else:
            layer_path.chmod(0o000)

    cas_root = tmp_path / "source-cas"
    try:
        with pytest.raises(ArtifactValidationError, match="changed|verification|grew"):
            layout.source(manifest, checkpoint).snapshot(_ref(), SourceCAS(cas_root))
    finally:
        layer_path.chmod(0o600)
    assert not _target(cas_root, layer).exists()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_hardlinked_source_blob_is_rejected(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer_path = layout.blobs / layers[0].digest.split(":", 1)[1]
    os.link(layer_path, tmp_path / "alias")
    with pytest.raises(ArtifactValidationError, match="unsafe"):
        layout.source(manifest).snapshot(_ref(), _cas(tmp_path))


def test_hardlink_created_after_initial_fstat_is_detected(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]
    layer_path = layout.blobs / layer.digest.split(":", 1)[1]
    alias = tmp_path / "late-hardlink"
    linked = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal linked
        if item.stage is SnapshotStage.AFTER_INITIAL_FSTAT and item.digest == layer.digest and not linked:
            linked = True
            os.link(layer_path, alias)
            with alias.open("ab") as stream:
                stream.write(b"mutation")

    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="changed|grew|verification"):
        layout.source(manifest, checkpoint).snapshot(_ref(), SourceCAS(cas_root))
    assert linked is True
    assert not _target(cas_root, layer).exists()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_root_directory_replacement_after_open_keeps_pinned_authority(tmp_path: Path) -> None:
    root = tmp_path / "layout"
    layout, manifest, _, _ = _direct_layout(root)
    moved = tmp_path / "opened-layout"
    replaced = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal replaced
        if item.stage is SnapshotStage.AFTER_ROOT_OPEN and not replaced:
            replaced = True
            root.rename(moved)
            root.mkdir()
            (root / "sentinel").write_text("replacement", encoding="utf-8")

    result = layout.source(manifest, checkpoint).snapshot(_ref(), _cas(tmp_path))
    assert result.manifest.descriptor == manifest
    assert (root / "sentinel").read_text(encoding="utf-8") == "replacement"


@pytest.mark.parametrize("component", ["blobs", "sha256"])
def test_fixed_component_replacement_after_open_keeps_pinned_authority(tmp_path: Path, component: str) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    replaced = False
    moved = tmp_path / f"opened-{component}"

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal replaced
        if replaced or item.stage is not SnapshotStage.AFTER_COMPONENT_OPEN or item.component != component:
            return
        replaced = True
        if component == "blobs":
            original = layout.root / "blobs"
            original.rename(moved)
            original.mkdir()
        else:
            original = layout.root / "blobs" / "sha256"
            original.rename(moved)
            original.mkdir()
        (original / "sentinel").write_text("replacement", encoding="utf-8")

    result = layout.source(manifest, checkpoint).snapshot(_ref(), _cas(tmp_path))
    assert result.manifest.descriptor == manifest
    assert replaced is True


@pytest.mark.parametrize("failure", ["size", "digest"])
def test_initial_source_size_and_digest_mismatch_fail_closed(tmp_path: Path, failure: str) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]
    path = layout.blobs / layer.digest.split(":", 1)[1]
    if failure == "size":
        path.write_bytes(b"different-size")
    else:
        path.write_bytes(b"other")
        raw = json.loads((layout.blobs / manifest.digest.split(":", 1)[1]).read_bytes())
        raw["layers"][0]["size"] = len(b"other")
        new_manifest = layout.add(raw, OCI_IMAGE_MANIFEST_MEDIA_TYPE)
        layout.top(new_manifest)
        manifest = new_manifest
    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="wrong size|verification"):
        layout.source(manifest).snapshot(_ref(), SourceCAS(cas_root))
    assert not _target(cas_root, layer).exists()


def test_leaf_rename_after_open_never_publishes_replacement_bytes(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]
    layer_path = layout.blobs / layer.digest.split(":", 1)[1]
    moved = tmp_path / "opened-layer"
    replaced = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal replaced
        if item.stage is SnapshotStage.AFTER_BLOB_OPEN and item.digest == layer.digest and not replaced:
            replaced = True
            layer_path.rename(moved)
            layer_path.write_bytes(b"replacement")

    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="changed"):
        layout.source(manifest, checkpoint).snapshot(_ref(), SourceCAS(cas_root))
    assert layer_path.read_bytes() == b"replacement"
    assert not _target(cas_root, layer).exists()


@pytest.mark.parametrize("poison", ["corrupt", "symlink", "fifo"])
def test_invalid_cas_target_is_atomically_repaired(tmp_path: Path, poison: str) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    cas_root = tmp_path / "source-cas"
    cas = SourceCAS(cas_root)
    target = _target(cas_root, layers[0])
    if poison == "corrupt":
        target.write_bytes(b"bad")
        target.chmod(0o400)
    elif poison == "symlink":
        outside = tmp_path / "outside"
        outside.write_bytes(b"outside")
        target.symlink_to(outside)
    else:
        os.mkfifo(target)

    result = layout.source(manifest).snapshot(_ref(), cas)

    assert stat.S_ISREG(os.lstat(target).st_mode)
    assert target.read_bytes() == b"layer"
    assert stat.S_IMODE(target.stat().st_mode) == 0o400
    cas.verify_image(result)


def test_interrupted_copy_removes_temporary_and_publishes_no_layer(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]

    def checkpoint(item: SnapshotCheckpoint) -> None:
        if item.stage is SnapshotStage.AFTER_COPY_CHUNK and item.digest == layer.digest:
            raise RuntimeError("producer interrupted")

    cas_root = tmp_path / "source-cas"
    with pytest.raises(RuntimeError, match="interrupted"):
        layout.source(manifest, checkpoint).snapshot(_ref(), SourceCAS(cas_root))
    assert not _target(cas_root, layer).exists()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_source_read_error_cleans_temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]
    layer_inode = (layout.blobs / layer.digest.split(":", 1)[1]).stat().st_ino
    real_read = oci_source.os.read
    injected = False

    def failing_read(file_fd: int, size: int) -> bytes:
        nonlocal injected
        if not injected and os.fstat(file_fd).st_ino == layer_inode:
            injected = True
            raise OSError("injected source read failure")
        return real_read(file_fd, size)

    monkeypatch.setattr(oci_source.os, "read", failing_read)
    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="cannot read OCI blob"):
        layout.source(manifest).snapshot(_ref(), SourceCAS(cas_root))
    assert injected is True
    assert not _target(cas_root, layer).exists()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_temp_fsync_error_cleans_temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]
    real_fsync = oci_source.os.fsync
    armed = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal armed
        if item.stage is SnapshotStage.BEFORE_FINAL_FSTAT and item.digest == layer.digest:
            armed = True

    def failing_fsync(file_fd: int) -> None:
        nonlocal armed
        if armed:
            armed = False
            raise OSError("injected temp fsync failure")
        real_fsync(file_fd)

    monkeypatch.setattr(oci_source.os, "fsync", failing_fsync)
    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="durably stage"):
        layout.source(manifest, checkpoint).snapshot(_ref(), SourceCAS(cas_root))
    assert not _target(cas_root, layer).exists()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_digest_lock_failure_cleans_temporary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")

    def fail_lock(_file_fd: int, _operation: int) -> None:
        raise OSError("injected flock failure")

    monkeypatch.setattr(oci_source.fcntl, "flock", fail_lock)
    cas_root = tmp_path / "source-cas"
    with pytest.raises(ArtifactValidationError, match="digest lock"):
        layout.source(manifest).snapshot(_ref(), SourceCAS(cas_root))
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_two_concurrent_callers_promote_each_digest_once(tmp_path: Path) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    cas = _cas(tmp_path)
    barrier = threading.Barrier(2)
    promoted: list[str] = []
    promotion_lock = threading.Lock()

    def checkpoint(item: SnapshotCheckpoint) -> None:
        if item.stage is SnapshotStage.AFTER_TEMP_FSYNC and item.digest == manifest.digest:
            barrier.wait(timeout=5)
        if item.stage is SnapshotStage.AFTER_PROMOTE and item.digest is not None:
            with promotion_lock:
                promoted.append(item.digest)

    source = layout.source(manifest, checkpoint)
    results = []
    errors = []

    def worker() -> None:
        try:
            results.append(source.snapshot(_ref(), cas))
        except BaseException as exc:  # pragma: no cover - asserted below
            errors.append(exc)

    threads = [threading.Thread(target=worker), threading.Thread(target=worker)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert all(not thread.is_alive() for thread in threads)
    assert errors == []
    assert len(results) == 2
    assert results[0].binding_digest == results[1].binding_digest
    assert promoted.count(manifest.digest) == 1
    cas.verify_image(results[0])
    assert not list((tmp_path / "source-cas" / "blobs" / "sha256").glob(".source-tmp-*"))


def test_two_processes_share_digest_lock_and_one_cas_target(tmp_path: Path) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    uri = f"oci-layout://{layout.root}@{manifest.digest}"
    cas_root = tmp_path / "source-cas"
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    results = context.Queue()
    processes = [
        context.Process(
            target=_process_snapshot_worker,
            args=(uri, os.fspath(cas_root), barrier, results),
        )
        for _ in range(2)
    ]
    try:
        for process in processes:
            process.start()
        for process in processes:
            process.join(timeout=20)
        outcomes = [results.get(timeout=2), results.get(timeout=2)]
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        results.close()

    assert all(process.exitcode == 0 for process in processes)
    assert [outcome[0] for outcome in outcomes] == ["ok", "ok"]
    assert outcomes[0][1] == outcomes[1][1]
    target = _target(cas_root, manifest)
    assert stat.S_ISREG(target.stat().st_mode)
    assert target.read_bytes() == (layout.blobs / target.name).read_bytes()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_source_deletion_after_promotion_does_not_affect_cas_parse_or_later_reads(tmp_path: Path) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    root_blob = layout.blobs / manifest.digest.split(":", 1)[1]
    removed = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal removed
        if item.stage is SnapshotStage.BEFORE_CAS_REOPEN and item.digest == manifest.digest and not removed:
            removed = True
            root_blob.unlink()

    cas = _cas(tmp_path)
    result = layout.source(manifest, checkpoint).snapshot(_ref(), cas)
    shutil.rmtree(layout.root)

    cas.verify_image(result)
    assert cas.read_metadata(result.manifest)


def test_cas_mutation_after_snapshot_is_detected(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    cas_root = tmp_path / "source-cas"
    cas = SourceCAS(cas_root)
    result = layout.source(manifest).snapshot(_ref(), cas)
    target = _target(cas_root, layers[0])
    target.chmod(0o600)
    target.write_bytes(b"corrupt")
    target.chmod(0o400)

    with pytest.raises(ArtifactValidationError, match="missing or corrupt"):
        cas.verify_image(result)


def test_replace_failure_cleans_temporary_and_returns_no_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    cas_root = tmp_path / "source-cas"

    def fail_replace(*_args, **_kwargs):
        raise OSError("injected replace failure")

    monkeypatch.setattr(oci_source.os, "replace", fail_replace)
    with pytest.raises(ArtifactValidationError, match="atomically promote"):
        layout.source(manifest).snapshot(_ref(), SourceCAS(cas_root))
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))


def test_parent_fsync_failure_after_replace_retains_verified_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    cas_root = tmp_path / "source-cas"
    cas = SourceCAS(cas_root)
    real_fsync = oci_source.os.fsync
    armed = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal armed
        if item.stage is SnapshotStage.BEFORE_PROMOTE and item.digest == manifest.digest:
            armed = True

    def fail_promoted_parent_once(file_fd: int) -> None:
        nonlocal armed
        if armed:
            armed = False
            raise OSError("injected parent fsync failure")
        real_fsync(file_fd)

    monkeypatch.setattr(oci_source.os, "fsync", fail_promoted_parent_once)
    with pytest.raises(ArtifactValidationError, match="atomically promote"):
        layout.source(manifest, checkpoint).snapshot(_ref(), cas)

    target = _target(cas_root, manifest)
    assert target.read_bytes() == (layout.blobs / target.name).read_bytes()
    assert not list((cas_root / "blobs" / "sha256").glob(".source-tmp-*"))

    monkeypatch.setattr(oci_source.os, "fsync", real_fsync)
    result = layout.source(manifest).snapshot(_ref(), cas)
    cas.verify_image(result)


def test_cas_root_replacement_never_cleans_up_or_creates_inside_replacement(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout")
    layer = layers[0]
    cas_root = tmp_path / "source-cas"
    moved = tmp_path / "opened-cas"
    cas = SourceCAS(cas_root)
    replaced = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal replaced
        if item.stage is SnapshotStage.AFTER_TEMP_FSYNC and item.digest == layer.digest and not replaced:
            replaced = True
            cas_root.rename(moved)
            cas_root.mkdir(mode=0o700)

    with pytest.raises(ArtifactValidationError, match="CAS authority changed"):
        layout.source(manifest, checkpoint).snapshot(_ref(), cas)

    assert list(cas_root.iterdir()) == []
    assert not list((moved / "blobs" / "sha256").glob(".source-tmp-*"))
    assert not _target(moved, layer).exists()


@pytest.mark.parametrize("component", ["blobs", "sha256", "locks"])
def test_cas_component_replacement_prevents_receipt_and_preserves_replacement(tmp_path: Path, component: str) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    cas_root = tmp_path / "source-cas"
    cas = SourceCAS(cas_root)
    moved = tmp_path / f"opened-{component}"
    replaced = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal replaced
        if item.stage is not SnapshotStage.AFTER_TEMP_FSYNC or item.digest != manifest.digest or replaced:
            return
        replaced = True
        if component == "blobs":
            original = cas_root / "blobs"
        elif component == "sha256":
            original = cas_root / "blobs" / "sha256"
        else:
            original = cas_root / "locks"
        original.rename(moved)
        original.mkdir(mode=0o700)

    with pytest.raises(ArtifactValidationError, match="CAS authority changed"):
        layout.source(manifest, checkpoint).snapshot(_ref(), cas)

    assert replaced is True
    if component == "blobs":
        assert list((cas_root / "blobs").iterdir()) == []
        old_blob_dir = moved / "sha256"
    elif component == "sha256":
        assert list((cas_root / "blobs" / "sha256").iterdir()) == []
        old_blob_dir = moved
    else:
        assert list((cas_root / "locks").iterdir()) == []
        old_blob_dir = cas_root / "blobs" / "sha256"
    assert not list(old_blob_dir.glob(".source-tmp-*"))


def test_local_archive_selects_same_ordered_graph_as_layout(tmp_path: Path) -> None:
    layout, manifest, config, layers = _direct_layout(
        tmp_path / "layout",
        layer_payloads=(b"first", b"second"),
    )
    archive = tmp_path / "image.oci.tar"
    _write_oci_archive(layout.root, archive)

    from_layout = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "layout-cas"))
    from_archive = LocalArchiveSource.parse(f"oci-archive://{archive}@{manifest.digest}").snapshot(
        _ref(), SourceCAS(tmp_path / "archive-cas")
    )

    assert from_archive.image.digest == from_layout.image.digest
    assert from_archive.manifest.descriptor == manifest
    assert from_archive.config.descriptor == config
    assert tuple(item.descriptor for item in from_archive.layers) == layers
    assert [item.ordinal for item in from_archive.image.layers] == [0, 1]


def test_local_archive_preserves_repeated_descriptor_occurrences(tmp_path: Path) -> None:
    layout, manifest, _, layers = _direct_layout(tmp_path / "layout", repeated=True)
    archive = tmp_path / "repeated.oci.tar"
    _write_oci_archive(layout.root, archive)

    image = LocalArchiveSource(archive=archive, root_digest=manifest.digest).snapshot(
        _ref(), SourceCAS(tmp_path / "archive-cas")
    )

    assert len(image.layers) == 2
    assert image.layers[0] == image.layers[1]
    assert tuple(item.descriptor for item in image.layers) == layers
    assert [item.ordinal for item in image.image.layers] == [0, 1]


def test_local_archive_index_selects_only_exact_linux_amd64_graph(tmp_path: Path) -> None:
    layout, index, manifest, config, layer = _index_layout(tmp_path / "layout")
    archive = tmp_path / "indexed.oci.tar"
    _write_oci_archive(layout.root, archive)

    image = LocalArchiveSource(archive=archive, root_digest=index.digest).snapshot(
        _ref(index.digest), SourceCAS(tmp_path / "archive-cas")
    )

    assert image.root.descriptor == index
    assert image.manifest.descriptor == manifest
    assert image.config.descriptor == config
    assert tuple(item.descriptor for item in image.layers) == (layer,)


def test_local_archive_same_inode_mutation_before_result_returns_no_snapshot(tmp_path: Path) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    archive = tmp_path / "mutable.oci.tar"
    _write_oci_archive(layout.root, archive)
    changed = False

    def checkpoint(item: SnapshotCheckpoint) -> None:
        nonlocal changed
        if item.stage is SnapshotStage.BEFORE_RESULT and not changed:
            changed = True
            with archive.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                stream.write(b"x")
                stream.flush()
                os.fsync(stream.fileno())

    source = LocalArchiveSource(archive, manifest.digest, checkpoint)
    with pytest.raises(ArtifactValidationError, match="changed during snapshot"):
        source.snapshot(_ref(), SourceCAS(tmp_path / "archive-cas"))
    assert changed is True


@pytest.mark.parametrize("kind", ["duplicate", "symlink", "unexpected", "compressed"])
def test_local_archive_rejects_ambiguous_or_non_plain_members(tmp_path: Path, kind: str) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout")
    archive = tmp_path / "bad.oci.tar"
    if kind == "compressed":
        with tarfile.open(archive, "w:gz") as stream:
            stream.add(layout.root / "oci-layout", arcname="oci-layout")
    else:
        _write_oci_archive(layout.root, archive)
        with tarfile.open(archive, "a") as stream:
            if kind == "duplicate":
                stream.add(layout.root / "oci-layout", arcname="oci-layout", recursive=False)
            elif kind == "symlink":
                member = tarfile.TarInfo("alias")
                member.type = tarfile.SYMTYPE
                member.linkname = "oci-layout"
                stream.addfile(member)
            else:
                member = tarfile.TarInfo("repositories")
                member.size = 0
                stream.addfile(member)

    with pytest.raises(ArtifactValidationError):
        LocalArchiveSource(archive=archive, root_digest=manifest.digest).snapshot(
            _ref(), SourceCAS(tmp_path / "archive-cas")
        )


@pytest.mark.parametrize("snapshot_kind", ["native-amd64", "acquisition-amd64", "acquisition-arm64"])
def test_materialize_image_hard_preserves_every_occurrence_and_canonical_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, snapshot_kind: str
) -> None:
    cas = SourceCAS(tmp_path / "source-cas")
    if snapshot_kind == "native-amd64":
        layout, manifest, _, _ = _direct_layout(tmp_path / "layout", repeated=True)
        image = layout.source(manifest).snapshot(_ref(), cas)
    else:
        architecture = snapshot_kind.removeprefix("acquisition-")
        layout, manifest, _, _ = _acquisition_layout(
            tmp_path / "layout",
            architecture=architecture,
            repeated=True,
        )
        image = layout.source(manifest).snapshot_acquisition(_ref(), cas, platform=f"linux/{architecture}")
    calls: list[tuple[int, float]] = []

    def fake_materialize(selected, ordinal, **kwargs):
        assert selected is image
        calls.append((ordinal, kwargs["timeout_seconds"]))
        return _derived_result(image, ordinal)

    monkeypatch.setattr(oci_materializer, "materialize_layer_hard", fake_materialize)
    receipt = oci_materializer.materialize_image_hard(
        image,
        source_cas_root=tmp_path / "source-cas",
        roots=object(),
        store=object(),
        packer_path=Path("/usr/bin/mksquashfs"),
        toolchain=object(),
        timeout_seconds=10.0,
    )

    assert [ordinal for ordinal, _ in calls] == [0, 1]
    assert all(0 < remaining <= 10.0 for _, remaining in calls)
    assert [result.receipt.ordinal for result in receipt.results] == [0, 1]
    assert receipt.source_snapshot_binding_digest == image.binding_digest
    assert receipt.manifest_digest == manifest.digest
    payload = receipt.to_dict()
    assert payload["retention"] == "none"
    assert payload["root_descriptor"] == manifest.to_dict()
    assert payload["config_descriptor"] == image.config.descriptor.to_dict()
    assert payload["platform"] == {"os": "linux", "architecture": image.image.platform.architecture}
    assert receipt.process == image.image.config.process
    assert not receipt.process.bootable
    assert receipt.layer_diff_ids == image.image.config.diff_ids
    assert [layer["ordinal"] for layer in payload["layers"]] == [0, 1]
    assert payload["layers"][0]["compressed"] == payload["layers"][1]["compressed"]
    expected_digest = (
        "sha256:" + hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    assert receipt.digest == expected_digest
    serialized = json.dumps(payload, sort_keys=True)
    assert os.fspath(tmp_path) not in serialized


def test_native_and_acquisition_amd64_materialization_receipt_bytes_are_identical(tmp_path, monkeypatch):
    layout, manifest, _, _ = _acquisition_layout(tmp_path / "layout", architecture="amd64", repeated=True)
    cas = SourceCAS(tmp_path / "source-cas")
    source = layout.source(manifest)
    native = source.snapshot(_ref(), cas)
    acquired = source.snapshot_acquisition(_ref(), cas, platform="linux/amd64")
    monkeypatch.setattr(
        oci_materializer,
        "materialize_layer_hard",
        lambda image, ordinal, **kwargs: _derived_result(image, ordinal),
    )
    receipts = [
        oci_materializer.materialize_image_hard(
            image,
            source_cas_root=tmp_path / "source-cas",
            roots=object(),
            store=object(),
            packer_path=Path("/usr/bin/mksquashfs"),
            toolchain=object(),
        )
        for image in (native, acquired)
    ]
    assert canonical_json_bytes(receipts[0].to_dict()) == canonical_json_bytes(receipts[1].to_dict())
    assert receipts[0].digest == receipts[1].digest


def test_materialize_image_hard_stops_after_first_failed_occurrence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout", layer_payloads=(b"one", b"two", b"three"))
    image = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "source-cas"))
    calls: list[int] = []

    def fake_materialize(selected, ordinal, **_kwargs):
        calls.append(ordinal)
        if ordinal == 1:
            raise oci_materializer.OCIHardWorkerError("oci-worker-internal", "injected failure")
        return _derived_result(selected, ordinal)

    monkeypatch.setattr(oci_materializer, "materialize_layer_hard", fake_materialize)
    with pytest.raises(oci_materializer.OCIHardWorkerError, match="injected failure"):
        oci_materializer.materialize_image_hard(
            image,
            source_cas_root=tmp_path / "source-cas",
            roots=object(),
            store=object(),
            packer_path=Path("/usr/bin/mksquashfs"),
            toolchain=object(),
        )

    assert calls == [0, 1]


def test_materialize_image_hard_callbacks_precede_next_occurrence_under_same_deadline(tmp_path, monkeypatch):
    from types import SimpleNamespace

    layout, manifest, _, _ = _direct_layout(tmp_path / "layout", layer_payloads=(b"one", b"two", b"three"))
    image = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "source-cas"))
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(oci_materializer, "time", SimpleNamespace(monotonic=lambda: clock.now))
    events = []
    callbacks = []
    remaining = []

    def materialize(selected, ordinal, **kwargs):
        events.append(("materialize", ordinal))
        remaining.append(kwargs["timeout_seconds"])
        return _derived_result(selected, ordinal)

    def on_layer(result):
        events.append(("callback", result.receipt.ordinal))
        callbacks.append(result)
        clock.now += 1

    monkeypatch.setattr(oci_materializer, "materialize_layer_hard", materialize)
    receipt = oci_materializer.materialize_image_hard(
        image,
        source_cas_root=tmp_path / "source-cas",
        roots=object(),
        store=object(),
        packer_path=Path("/usr/bin/mksquashfs"),
        toolchain=object(),
        timeout_seconds=10,
        on_layer=on_layer,
    )

    assert events == [
        ("materialize", 0),
        ("callback", 0),
        ("materialize", 1),
        ("callback", 1),
        ("materialize", 2),
        ("callback", 2),
    ]
    assert remaining == [10, 9, 8]
    assert tuple(callbacks) == receipt.results
    assert all(callback is result for callback, result in zip(callbacks, receipt.results, strict=True))


@pytest.mark.parametrize("fail_ordinal", [0, 2])
def test_materialize_image_hard_propagates_callback_failure_without_later_or_final_success(
    tmp_path, monkeypatch, fail_ordinal
):
    layout, manifest, _, _ = _direct_layout(tmp_path / "layout", layer_payloads=(b"one", b"two", b"three"))
    image = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "source-cas"))
    events = []
    injected = RuntimeError("publication failed")

    def materialize(selected, ordinal, **kwargs):
        events.append(("materialize", ordinal))
        return _derived_result(selected, ordinal)

    def on_layer(result):
        events.append(("callback", result.receipt.ordinal))
        if result.receipt.ordinal == fail_ordinal:
            raise injected

    monkeypatch.setattr(oci_materializer, "materialize_layer_hard", materialize)
    with pytest.raises(RuntimeError) as caught:
        oci_materializer.materialize_image_hard(
            image,
            source_cas_root=tmp_path / "source-cas",
            roots=object(),
            store=object(),
            packer_path=Path("/usr/bin/mksquashfs"),
            toolchain=object(),
            on_layer=on_layer,
        )

    assert caught.value is injected
    assert events == [
        event for ordinal in range(fail_ordinal + 1) for event in (("materialize", ordinal), ("callback", ordinal))
    ]


@pytest.mark.parametrize("layer_count", [1, 3])
def test_materialize_image_hard_callback_exhaustion_blocks_next_layer_and_final_success(
    tmp_path, monkeypatch, layer_count
):
    from types import SimpleNamespace

    layout, manifest, _, _ = _direct_layout(tmp_path / "layout", layer_payloads=(b"layer",) * layer_count)
    image = layout.source(manifest).snapshot(_ref(), SourceCAS(tmp_path / "source-cas"))
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(oci_materializer, "time", SimpleNamespace(monotonic=lambda: clock.now))
    events = []

    def materialize(selected, ordinal, **kwargs):
        events.append(("materialize", ordinal))
        return _derived_result(selected, ordinal)

    def on_layer(result):
        events.append(("callback", result.receipt.ordinal))
        clock.now = 10

    monkeypatch.setattr(oci_materializer, "materialize_layer_hard", materialize)
    with pytest.raises(oci_materializer.OCIHardWorkerError, match="deadline expired"):
        oci_materializer.materialize_image_hard(
            image,
            source_cas_root=tmp_path / "source-cas",
            roots=object(),
            store=object(),
            packer_path=Path("/usr/bin/mksquashfs"),
            toolchain=object(),
            timeout_seconds=10,
            on_layer=on_layer,
        )

    assert events == [("materialize", 0), ("callback", 0)]


def _acquisition_layout(
    root,
    *,
    architecture="arm64",
    plain=False,
    bad_diff_id=False,
    wire_payload=None,
    raw=b"platform-independent layer bytes" * 32,
    repeated=False,
):
    wire = raw if plain else gzip.compress(raw, mtime=0)
    layout, _manifest, _config, _layers = _direct_layout(root, layer_payloads=(wire,))
    layer = layout.add(
        wire if wire_payload is None else wire_payload,
        "application/vnd.oci.image.layer.v1.tar" if plain else OCI_LAYER_GZIP_MEDIA_TYPE,
    )
    config = layout.add(
        {
            "architecture": architecture,
            "os": "linux",
            "rootfs": {
                "type": "layers",
                "diff_ids": ["sha256:" + ("0" * 64 if bad_diff_id else hashlib.sha256(raw).hexdigest())]
                * (2 if repeated else 1),
            },
        },
        OCI_IMAGE_CONFIG_MEDIA_TYPE,
    )
    manifest = layout.add(
        {
            "schemaVersion": 2,
            "mediaType": OCI_IMAGE_MANIFEST_MEDIA_TYPE,
            "config": config.to_dict(),
            "layers": [layer.to_dict()] * (2 if repeated else 1),
        },
        OCI_IMAGE_MANIFEST_MEDIA_TYPE,
    )
    layout.top(manifest)
    return layout, manifest, layer, raw


@pytest.mark.parametrize("architecture", ["amd64", "arm64"])
@pytest.mark.parametrize("plain", [False, True])
@pytest.mark.parametrize("archived", [False, True])
def test_acquisition_source_verifies_diffids_and_preserves_native_type_boundary(
    tmp_path, architecture, plain, archived
):
    layout, manifest, layer, _raw = _acquisition_layout(tmp_path / "layout", architecture=architecture, plain=plain)
    if archived:
        archive = tmp_path / "image.tar"
        _write_oci_archive(layout.root, archive)
        source = LocalArchiveSource(archive, manifest.digest)
    else:
        source = layout.source(manifest)
    cas = _cas(tmp_path)
    result = source.snapshot_acquisition(_ref(manifest.digest), cas, platform="linux/" + architecture)
    assert isinstance(result, SnapshottedOCIArchive)
    assert not isinstance(result, SnapshottedOCIImage)
    assert result.image.platform.architecture == architecture
    assert result.root.descriptor == result.manifest.descriptor == manifest
    assert result.layers[0].descriptor == layer
    assert result.image.source.platform.architecture == architecture
    with pytest.raises(ArtifactValidationError, match="must contain an OCIImage"):
        SnapshottedOCIImage(result.image, result.root, result.manifest, result.config, result.layers)
    if architecture == "arm64":
        with pytest.raises(ArtifactValidationError, match="exactly linux/amd64"):
            source.snapshot(_ref(manifest.digest), cas)


@pytest.mark.parametrize("failure", ["diffid", "gzip", "truncated", "trailing", "size", "digest"])
def test_acquisition_source_rejects_invalid_layer_bytes_and_diffids(tmp_path, failure):
    wire = {
        "gzip": b"not gzip",
        "truncated": gzip.compress(b"data", mtime=0)[:-4],
        "trailing": gzip.compress(b"data", mtime=0) + b"extra",
    }.get(failure)
    layout, manifest, layer, _raw = _acquisition_layout(
        tmp_path / "layout",
        bad_diff_id=failure == "diffid",
        wire_payload=wire,
        raw=b"highly compressible bytes" * 1024,
    )
    if failure == "digest":
        path = layout.blobs / layer.digest.split(":")[1]
        payload = path.read_bytes()
        path.write_bytes(b"x" + payload[1:])
    with pytest.raises(
        ArtifactValidationError,
        match={
            "diffid": "DiffID mismatch",
            "gzip": "not valid gzip",
            "truncated": "truncated",
            "trailing": "trailing",
            "size": "size limit",
            "digest": "failed verification",
        }[failure],
    ):
        layout.source(manifest).snapshot_acquisition(
            _ref(manifest.digest),
            _cas(tmp_path),
            platform="linux/arm64",
            maximum_bytes=2048 if failure == "size" else 1024 * 1024,
        )


def test_acquisition_source_checks_verification_deadline(tmp_path, monkeypatch):
    layout, manifest, _layer, _raw = _acquisition_layout(tmp_path / "layout")
    cas = _cas(tmp_path)
    ticks = iter([0.0, 301.0])
    monkeypatch.setattr(oci_source.time, "monotonic", lambda: next(ticks))
    with pytest.raises(ArtifactValidationError, match="timed out"):
        layout.source(manifest).snapshot_acquisition(_ref(manifest.digest), cas, platform="linux/arm64")


def test_acquisition_source_rejects_conflicting_root_platform_declaration(tmp_path):
    layout, manifest, _layer, _raw = _acquisition_layout(tmp_path / "layout")
    document = json.loads((layout.root / "index.json").read_bytes())
    document["manifests"][0]["platform"] = {"os": "linux", "architecture": "amd64"}
    (layout.root / "index.json").write_text(json.dumps(document))
    with pytest.raises(ArtifactValidationError, match="root platform must target exactly linux/arm64"):
        layout.source(manifest).snapshot_acquisition(_ref(manifest.digest), _cas(tmp_path), platform="linux/arm64")


def _acquisition_layout_intake_bytes(layout, manifest, layer):
    manifest_document = json.loads((layout.blobs / manifest.digest.removeprefix("sha256:")).read_bytes())
    metadata_bytes = sum((layout.root / name).stat().st_size for name in ("oci-layout", "index.json"))
    return metadata_bytes + manifest.size + manifest_document["config"]["size"] + layer.size


@pytest.mark.parametrize("warm", [False, True])
def test_acquisition_layout_rejects_selected_payload_before_copy_even_when_cached(tmp_path, warm):
    layout, manifest, layer, _raw = _acquisition_layout(tmp_path / "layout", plain=True, raw=b"x" * 8192)
    cas = _cas(tmp_path)
    source = layout.source(manifest)
    if warm:
        source.snapshot_acquisition(None, cas, platform="linux/arm64")
    events = []
    bounded_source = layout.source(manifest, events.append)
    with pytest.raises(ArtifactValidationError):
        bounded_source.snapshot_acquisition(
            None,
            cas,
            platform="linux/arm64",
            maximum_bytes=_acquisition_layout_intake_bytes(layout, manifest, layer) - 1,
        )
    assert not any(event.digest == layer.digest for event in events)
    target = _target(tmp_path / "source-cas", layer)
    assert target.exists() is warm
    if warm:
        assert target.read_bytes() == b"x" * 8192
    assert not list((tmp_path / "source-cas" / "blobs" / "sha256").glob(".source-tmp-*"))
    assert (
        _target(tmp_path / "source-cas", manifest).read_bytes()
        == (layout.blobs / manifest.digest.removeprefix("sha256:")).read_bytes()
    )


@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("repeated", [False, True])
def test_acquisition_layout_exact_budget_charges_metadata_and_unique_selected_blobs(tmp_path, warm, repeated):
    layout, manifest, layer, _raw = _acquisition_layout(tmp_path / "layout", raw=b"small layer", repeated=repeated)
    unused = layout.add(b"unused" * 8192, OCI_LAYER_GZIP_MEDIA_TYPE)
    cas = _cas(tmp_path)
    if warm:
        layout.source(manifest).snapshot_acquisition(None, cas, platform="linux/arm64")
    events = []
    result = layout.source(manifest, events.append).snapshot_acquisition(
        None,
        cas,
        platform="linux/arm64",
        maximum_bytes=_acquisition_layout_intake_bytes(layout, manifest, layer),
    )
    assert len(result.layers) == (2 if repeated else 1)
    assert all(member.descriptor == layer for member in result.layers)
    assert (
        sum(event.stage == SnapshotStage.AFTER_INITIAL_FSTAT and event.digest == layer.digest for event in events) == 1
    )
    assert not _target(tmp_path / "source-cas", unused).exists()
    assert (
        _target(tmp_path / "source-cas", layer).read_bytes()
        == (layout.blobs / layer.digest.removeprefix("sha256:")).read_bytes()
    )


@pytest.mark.parametrize("metadata_name", ["oci-layout", "index.json"])
def test_acquisition_layout_rejects_metadata_budget_before_any_cas_copy(tmp_path, metadata_name):
    layout, manifest, _layer, _raw = _acquisition_layout(tmp_path / "layout", raw=b"small")
    marker_size = (layout.root / "oci-layout").stat().st_size
    maximum_bytes = marker_size - 1
    if metadata_name == "index.json":
        maximum_bytes += (layout.root / "index.json").stat().st_size
    events = []
    cas = _cas(tmp_path)
    with pytest.raises(ArtifactValidationError):
        layout.source(manifest, events.append).snapshot_acquisition(
            None, cas, platform="linux/arm64", maximum_bytes=maximum_bytes
        )
    assert all(event.digest is None for event in events)
    assert list((tmp_path / "source-cas" / "blobs" / "sha256").iterdir()) == []


def test_acquisition_layout_pinned_top_index_is_charged_once(tmp_path):
    layout, manifest, layer, _raw = _acquisition_layout(tmp_path / "layout", raw=b"small")
    index_path = layout.root / "index.json"
    index_document = json.loads(index_path.read_bytes())
    index_document["manifests"][0]["platform"] = {"os": "linux", "architecture": "arm64"}
    index_path.write_bytes(json.dumps(index_document).encode())
    index_bytes = (layout.root / "index.json").read_bytes()
    index_digest = "sha256:" + hashlib.sha256(index_bytes).hexdigest()
    result = LocalLayoutSource(layout.root, index_digest).snapshot_acquisition(
        None,
        _cas(tmp_path),
        platform="linux/arm64",
        maximum_bytes=_acquisition_layout_intake_bytes(layout, manifest, layer),
    )
    assert result.root.descriptor.digest == index_digest
    assert result.manifest.descriptor == manifest
    assert _target(tmp_path / "source-cas", result.root.descriptor).read_bytes() == index_bytes


@pytest.mark.parametrize("oversized", ["selected", "unreferenced"])
def test_acquisition_archive_rejects_complete_carrier_before_staging(tmp_path, monkeypatch, oversized):
    layout, manifest, _layer, _raw = _acquisition_layout(
        tmp_path / "layout", plain=True, raw=b"x" * 65536 if oversized == "selected" else b"small"
    )
    if oversized == "unreferenced":
        layout.add(b"unreferenced" * 65536, OCI_LAYER_GZIP_MEDIA_TYPE)
    archive = tmp_path / "image.tar"
    _write_oci_archive(layout.root, archive)
    staged = []
    original_write = oci_source._write_archive_member

    def record_stage(tar, member, target, **kwargs):
        staged.append(member.name)
        return original_write(tar, member, target, **kwargs)

    monkeypatch.setattr(oci_source, "_write_archive_member", record_stage)
    cas = _cas(tmp_path)
    with pytest.raises(ArtifactValidationError):
        LocalArchiveSource(archive, manifest.digest).snapshot_acquisition(
            None, cas, platform="linux/arm64", maximum_bytes=16384
        )
    assert staged == []
    assert list((tmp_path / "source-cas" / "blobs" / "sha256").iterdir()) == []


def test_acquisition_archive_exact_carrier_budget_includes_unused_blobs_and_padding(tmp_path):
    layout, manifest, layer, _raw = _acquisition_layout(tmp_path / "layout", raw=b"small", repeated=True)
    unused = layout.add(b"unused" * 4096, OCI_LAYER_GZIP_MEDIA_TYPE)
    archive = tmp_path / "image.tar"
    _write_oci_archive(layout.root, archive)
    carrier_bytes = archive.stat().st_size
    cas = _cas(tmp_path)
    source = LocalArchiveSource(archive, manifest.digest)
    result = source.snapshot_acquisition(None, cas, platform="linux/arm64", maximum_bytes=carrier_bytes)
    assert len(result.layers) == 2
    assert result.layers[0] == result.layers[1]
    assert _target(tmp_path / "source-cas", layer).exists()
    assert not _target(tmp_path / "source-cas", unused).exists()
    events = []
    with pytest.raises(ArtifactValidationError):
        LocalArchiveSource(archive, manifest.digest, events.append).snapshot_acquisition(
            None, cas, platform="linux/arm64", maximum_bytes=carrier_bytes - 1
        )
    assert events == []


def test_acquisition_decompression_budget_still_charges_repeated_occurrences(tmp_path):
    raw = b"x" * 1024
    layout, manifest, layer, _raw = _acquisition_layout(tmp_path / "layout", raw=raw, repeated=True)
    maximum_bytes = max(len(raw), _acquisition_layout_intake_bytes(layout, manifest, layer))
    assert maximum_bytes < 2 * len(raw)
    cas = _cas(tmp_path)
    with pytest.raises(ArtifactValidationError):
        layout.source(manifest).snapshot_acquisition(None, cas, platform="linux/arm64", maximum_bytes=maximum_bytes)
    # Compressed intake fits exactly once; the independent decompression pass
    # rejects the second occurrence, not the shared CAS blob.
    assert (
        _target(tmp_path / "source-cas", layer).read_bytes()
        == (layout.blobs / layer.digest.removeprefix("sha256:")).read_bytes()
    )
