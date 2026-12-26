"""PR4 first-pass layer intake and source-lease acceptance tests."""

from __future__ import annotations

import errno
import gzip
import hashlib
import io
import json
import os
import pickle
import struct
import sys
import tarfile
import tempfile
import threading
from copy import copy, deepcopy
from dataclasses import replace
from pathlib import Path

import pytest

import palimpsest_local.oci_converter as oci_converter
import palimpsest_local.oci_packer as oci_packer
from palimpsest_local.errors import ArtifactValidationError
from palimpsest_local.oci_changeset import EntryKind
from palimpsest_local.oci_converter import (
    DEFAULT_LAYER_CONVERSION_LIMITS,
    LAYER_INTAKE_POLICY_ID,
    LayerIntakeError,
    RegularPayloadRef,
    stage_layer,
)
from palimpsest_local.oci_image import OCIImageRef
from palimpsest_local.oci_packer import (
    SQUASHFS_PACK_POLICY_ID,
    SQUASHFS_STRUCTURAL_VERIFIER_ID,
    SquashFSPackError,
    SquashFSPackExecution,
    SquashFSPackPolicy,
    pack_staged_squashfs,
)
from palimpsest_local.oci_provenance import (
    DOCKER_IMAGE_CONFIG_MEDIA_TYPE,
    DOCKER_IMAGE_MANIFEST_MEDIA_TYPE,
    DOCKER_LAYER_GZIP_MEDIA_TYPE,
    OCI_IMAGE_CONFIG_MEDIA_TYPE,
    OCI_IMAGE_MANIFEST_MEDIA_TYPE,
    OCI_LAYER_GZIP_MEDIA_TYPE,
    OCI_LAYER_MEDIA_TYPE,
    Descriptor,
)
from palimpsest_local.oci_source import LeasedSourceLayer, LocalLayoutSource, SourceCAS, SourceLeaseError


def _tar(*members: tarfile.TarInfo, payloads: dict[str, bytes] | None = None) -> bytes:
    output = io.BytesIO()
    payloads = payloads or {}
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for member in members:
            payload = payloads.get(member.name)
            archive.addfile(member, io.BytesIO(payload) if payload is not None else None)
    return output.getvalue()


def _file(name: str, payload: bytes = b"payload") -> tuple[tarfile.TarInfo, bytes]:
    member = tarfile.TarInfo(name)
    member.size = len(payload)
    member.mode = 0o644
    return member, payload


def _assert_single_file_normalized_tar(
    tar_snapshot: bytes,
    member: tarfile.TarInfo,
    payload: bytes,
) -> None:
    with tarfile.open(fileobj=io.BytesIO(tar_snapshot), mode="r:") as archive:
        assert archive.getnames() == [".", member.name]
        assert archive.getmember(".").isdir()
        packed_member = archive.getmember(member.name)
        packed_payload = archive.extractfile(packed_member)
        assert packed_member.isfile()
        assert packed_payload is not None
        assert packed_payload.read() == payload


def _descriptor(payload: bytes, media_type: str) -> Descriptor:
    return Descriptor(
        media_type=media_type,
        digest=f"sha256:{hashlib.sha256(payload).hexdigest()}",
        size=len(payload),
    )


def _replace_first_header_field(payload: bytes, start: int, end: int, value: bytes) -> bytes:
    return _replace_header_field(payload, 0, start, end, value)


def _replace_header_field(payload: bytes, header_offset: int, start: int, end: int, value: bytes) -> bytes:
    changed = bytearray(payload)
    changed[header_offset + start : header_offset + end] = value.ljust(end - start, b"\0")
    changed[header_offset + 148 : header_offset + 156] = b" " * 8
    checksum = sum(changed[header_offset : header_offset + 512])
    changed[header_offset + 148 : header_offset + 156] = f"{checksum:06o}".encode() + b"\0 "
    return bytes(changed)


def _snapshot(
    tmp_path: Path,
    uncompressed: bytes,
    media_type: str,
    *,
    expected_diff_id: str | None = None,
    compressed_override: bytes | None = None,
):
    compressed = (
        gzip.compress(uncompressed, mtime=0)
        if media_type in {OCI_LAYER_GZIP_MEDIA_TYPE, DOCKER_LAYER_GZIP_MEDIA_TYPE}
        else uncompressed
    )
    if compressed_override is not None:
        compressed = compressed_override
    layer = _descriptor(compressed, media_type)
    diff_id = expected_diff_id or f"sha256:{hashlib.sha256(uncompressed).hexdigest()}"
    root = tmp_path / f"layout-{len(list(tmp_path.iterdir()))}"
    blobs = root / "blobs" / "sha256"
    blobs.mkdir(parents=True)
    (root / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}', encoding="utf-8")

    def add_json(value: object, kind: str) -> Descriptor:
        payload = json.dumps(value, separators=(",", ":")).encode()
        descriptor = _descriptor(payload, kind)
        (blobs / descriptor.digest.split(":", 1)[1]).write_bytes(payload)
        return descriptor

    (blobs / layer.digest.split(":", 1)[1]).write_bytes(compressed)
    docker_profile = media_type == DOCKER_LAYER_GZIP_MEDIA_TYPE
    config_media_type = DOCKER_IMAGE_CONFIG_MEDIA_TYPE if docker_profile else OCI_IMAGE_CONFIG_MEDIA_TYPE
    manifest_media_type = DOCKER_IMAGE_MANIFEST_MEDIA_TYPE if docker_profile else OCI_IMAGE_MANIFEST_MEDIA_TYPE
    config = add_json(
        {
            "architecture": "amd64",
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [diff_id]},
        },
        config_media_type,
    )
    manifest = add_json(
        {
            "schemaVersion": 2,
            "mediaType": manifest_media_type,
            "config": config.to_dict(),
            "layers": [layer.to_dict()],
        },
        manifest_media_type,
    )
    (root / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": [manifest.to_dict()]}, separators=(",", ":")),
        encoding="utf-8",
    )
    cas = SourceCAS(tmp_path / f"cas-{len(list(tmp_path.iterdir()))}")
    reference = OCIImageRef(
        registry="registry.example.com",
        repository="team/app",
        requested_reference="registry.example.com/team/app:latest",
    )
    image = LocalLayoutSource.parse(f"oci-layout://{root}@{manifest.digest}").snapshot(reference, cas)
    return cas, image, compressed


def _fake_mksquashfs(tmp_path: Path, *, behavior: str = "ok") -> tuple[Path, str]:
    packer = tmp_path / f"fake-mksquashfs-{behavior}"
    packer.write_text(
        f"""#!{sys.executable}
import hashlib
import pathlib
import struct
import sys
import time

BEHAVIOR = {behavior!r}
if sys.argv[1:] == ["-version"]:
    print("mksquashfs version 4.7.5 (fixture)")
    raise SystemExit(0)
if BEHAVIOR == "exit":
    raise SystemExit(23)
if BEHAVIOR == "sleep":
    time.sleep(30)
if BEHAVIOR == "missing":
    raise SystemExit(0)
payload = sys.stdin.buffer.read()
expected = [
    "-", "layer.squashfs", "-tar", "-noappend", "-xattrs", "-comp", "zstd", "-Xcompression-level", "3",
    "-mkfs-time", "0", "-processors", "1", "-no-progress",
    "-root-mode", "755", "-root-uid", "0", "-root-gid", "0", "-root-time", "0",
]
if sys.argv[1:] != expected:
    raise SystemExit(24)
if BEHAVIOR == "bad":
    pathlib.Path("layer.squashfs").write_bytes(b"not-squashfs")
    raise SystemExit(0)
tail = hashlib.sha256(payload).digest() + hashlib.sha256("\\0".join(sys.argv[3:]).encode()).digest()
bytes_used = 96 + len(tail)
image_size = ((bytes_used + 511) // 512) * 512
superblock = struct.pack(
    "<5I6H8Q",
    0x73717368, 1, 0, 131072, 0,
    6, 17, 0, 1, 4, 0,
    0, bytes_used,
    144, 2**64 - 1, 96, 112, 2**64 - 1, 2**64 - 1,
)
pathlib.Path("layer.squashfs").write_bytes(superblock + tail + b"\\0" * (image_size - bytes_used))
""",
        encoding="utf-8",
    )
    packer.chmod(0o700)
    return packer, hashlib.sha256(packer.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "media_type",
    [OCI_LAYER_MEDIA_TYPE, OCI_LAYER_GZIP_MEDIA_TYPE, DOCKER_LAYER_GZIP_MEDIA_TYPE],
)
def test_plain_oci_gzip_and_docker_gzip_produce_the_same_validated_tar(
    tmp_path: Path,
    media_type: str,
) -> None:
    member, payload = _file("etc/message", b"hello")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, compressed = _snapshot(tmp_path, uncompressed, media_type)

    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        assert staged.receipt.policy_id == LAYER_INTAKE_POLICY_ID
        assert staged.receipt.policy_fingerprint == DEFAULT_LAYER_CONVERSION_LIMITS.fingerprint
        assert staged.receipt.compressed_size == len(compressed)
        assert staged.receipt.uncompressed_size == len(uncompressed)
        assert staged.receipt.diff_id == f"sha256:{hashlib.sha256(uncompressed).hexdigest()}"
        assert [(item.path, item.kind, item.size) for item in staged.members] == [("etc/message", "file", 5)]
        assert b"".join(staged.chunks(511)) == uncompressed


def test_source_layer_lease_requires_verified_eof_and_is_single_use(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(SourceLeaseError, match="not consumed"):
        with cas.lease_layer(image, 0) as lease:
            next(lease.chunks(1))

    with cas.lease_layer(image, 0) as lease:
        assert b"".join(lease.chunks(257)) == uncompressed
        with pytest.raises(SourceLeaseError, match="single-use"):
            next(lease.chunks())


def test_source_layer_lease_is_immutable_and_cannot_be_copied(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as lease:
        with pytest.raises(AttributeError):
            lease.diff_id = f"sha256:{hashlib.sha256(uncompressed).hexdigest()}"  # type: ignore[misc]
        with pytest.raises(SourceLeaseError, match="cannot be copied"):
            copy(lease)
        with pytest.raises(SourceLeaseError, match="cannot be copied"):
            deepcopy(lease)
        b"".join(lease.chunks())


def test_foreign_thread_context_exit_still_revokes_leaf_fd(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    context = cas.lease_layer(image, 0)
    lease = context.__enter__()
    failures: list[BaseException] = []

    def exit_context() -> None:
        try:
            context.__exit__(None, None, None)
        except BaseException as exc:
            failures.append(exc)

    thread = threading.Thread(target=exit_context)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
    assert len(failures) == 1
    assert isinstance(failures[0], SourceLeaseError)
    with pytest.raises(SourceLeaseError, match="closed"):
        next(lease.chunks())


def test_layer_intake_rejects_raw_paths_and_wrong_diffid(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    with pytest.raises(LayerIntakeError, match="oci-source-lease"):
        with stage_layer(tmp_path):  # type: ignore[arg-type]
            pass

    cas, image, _ = _snapshot(
        tmp_path,
        uncompressed,
        OCI_LAYER_MEDIA_TYPE,
        expected_diff_id="sha256:" + "0" * 64,
    )
    with pytest.raises(LayerIntakeError, match="oci-diffid"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_linux_literal_backslash_paths_remain_distinct_through_normalization(tmp_path: Path) -> None:
    literal, literal_payload = _file(r"tree\name", b"literal")
    separated, separated_payload = _file("tree/name", b"separated")
    reserved_literal, reserved_payload = _file(r".palimpsest\state", b"ordinary")
    hardlink = tarfile.TarInfo(r"hard\link")
    hardlink.type = tarfile.LNKTYPE
    hardlink.linkname = r"tree\name"
    whiteout = tarfile.TarInfo(r"tree/.wh.name\gone")
    uncompressed = _tar(
        literal,
        separated,
        reserved_literal,
        hardlink,
        whiteout,
        payloads={
            literal.name: literal_payload,
            separated.name: separated_payload,
            reserved_literal.name: reserved_payload,
        },
    )
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        entries = staged.changeset.by_path()
        assert entries[r"tree\name"].payload is not None
        assert entries["tree/name"].payload is not None
        assert entries[r".palimpsest\state"].payload is not None
        assert entries[r"hard\link"].link_target == r"tree\name"
        assert entries[r"tree/name\gone"].kind is EntryKind.WHITEOUT
        assert "tree/name/gone" not in entries
        output = io.BytesIO()
        staged.emit_overlay_tar(output)
        output.seek(0)
        with tarfile.open(fileobj=output, mode="r:") as archive:
            names = {member.name: member for member in archive}
        assert r"tree\name" in names and "tree/name" in names
        assert names[r"hard\link"].linkname == r"tree\name"
        assert r"tree/name\gone" in names and "tree/name/gone" not in names


@pytest.mark.parametrize("name", ["/absolute", "tree/../escape", "../escape"])
def test_literal_backslash_admission_does_not_weaken_slash_path_rejections(tmp_path: Path, name: str) -> None:
    member, payload = _file(name)
    cas, image, _ = _snapshot(
        tmp_path,
        _tar(member, payloads={member.name: payload}),
        OCI_LAYER_MEDIA_TYPE,
    )
    with pytest.raises(LayerIntakeError, match="oci-invalid-path"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


@pytest.mark.parametrize("mutation", ["truncated", "crc", "trailing", "codec"])
def test_corrupt_or_mismatched_gzip_fails_closed(tmp_path: Path, mutation: str) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    compressed = bytearray(gzip.compress(uncompressed, mtime=0))
    if mutation == "truncated":
        changed = bytes(compressed[:-3])
    elif mutation == "crc":
        compressed[-8] ^= 0xFF
        changed = bytes(compressed)
    elif mutation == "trailing":
        changed = bytes(compressed) + b"junk"
    else:
        changed = uncompressed
    cas, image, _ = _snapshot(
        tmp_path,
        uncompressed,
        OCI_LAYER_GZIP_MEDIA_TYPE,
        compressed_override=changed,
    )
    with pytest.raises(LayerIntakeError, match="oci-gzip"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


@pytest.mark.parametrize(
    "member",
    [
        tarfile.TarInfo(".palimpsest"),
        tarfile.TarInfo("./.palimpsest/state"),
        tarfile.TarInfo(".wh..palimpsest"),
    ],
)
def test_reserved_tree_is_rejected_for_members_and_whiteout_targets(tmp_path: Path, member: tarfile.TarInfo) -> None:
    member.size = 0
    uncompressed = _tar(member)
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="oci-reserved-path"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_reserved_tree_is_rejected_for_pax_path_and_hardlink_target(tmp_path: Path) -> None:
    pax = tarfile.TarInfo("allowed")
    pax.pax_headers = {"path": ".palimpsest/pax"}
    hardlink = tarfile.TarInfo("link")
    hardlink.type = tarfile.LNKTYPE
    hardlink.linkname = ".palimpsest/target"
    for uncompressed in (_tar(pax), _tar(hardlink)):
        cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
        with pytest.raises(LayerIntakeError, match="oci-reserved-path"):
            with cas.lease_layer(image, 0) as lease, stage_layer(lease):
                pass


@pytest.mark.parametrize(
    "member_type,encoded_mode,permissions",
    [
        (tarfile.REGTYPE, 0o100640, 0o640),
        (tarfile.DIRTYPE, 0o40750, 0o750),
        (tarfile.SYMTYPE, 0o120777, 0o777),
        (tarfile.LNKTYPE, 0o100640, 0o640),
    ],
)
def test_matching_tar_mode_type_bits_preserve_permissions_and_ownership(
    tmp_path: Path, member_type: bytes, encoded_mode: int, permissions: int
) -> None:
    target, payload = _file("target", b"x")
    member = tarfile.TarInfo("entry")
    member.type = member_type
    member.linkname = "target" if member_type in (tarfile.SYMTYPE, tarfile.LNKTYPE) else ""
    member.uid, member.gid = 123, 456
    uncompressed = _replace_header_field(
        _tar(target, member, payloads={"target": payload}), 1024, 100, 108, f"{encoded_mode:07o}".encode()
    )
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        actual = staged.members[-1]
        assert (actual.mode, actual.uid, actual.gid) == (permissions, 123, 456)
        assert actual.link_target == member.linkname


@pytest.mark.parametrize(
    "member_type,encoded_mode",
    [(tarfile.REGTYPE, 0o40755), (tarfile.DIRTYPE, 0o100755), (tarfile.SYMTYPE, 0o100777), (tarfile.REGTYPE, 0o200644)],
)
def test_contradictory_or_unknown_tar_mode_bits_are_rejected(
    tmp_path: Path, member_type: bytes, encoded_mode: int
) -> None:
    member = tarfile.TarInfo("entry")
    member.type = member_type
    if member_type == tarfile.SYMTYPE:
        member.linkname = "target"
    uncompressed = _replace_first_header_field(_tar(member), 100, 108, f"{encoded_mode:07o}".encode())
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="oci-(numeric-metadata|member-mode)"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_pax_numeric_metadata_is_applied_without_parser_differential(tmp_path: Path) -> None:
    member, payload = _file("value", b"x")
    member.pax_headers = {"uid": "123", "gid": "456", "mtime": "7.000"}
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        actual = staged.members[0]
        assert (actual.uid, actual.gid, actual.mtime) == (123, 456, 7)


@pytest.mark.parametrize("key,value", [("uid", "-1"), ("uid", "1e3"), ("mtime", "1.5")])
def test_invalid_or_contradictory_pax_numeric_metadata_is_rejected(
    tmp_path: Path,
    key: str,
    value: str,
) -> None:
    member, payload = _file("value", b"x")
    member.pax_headers = {key: value}
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="oci-pax-metadata"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_pax_size_override_controls_physical_member_framing(tmp_path: Path) -> None:
    member, payload = _file("value", b"x")
    member.pax_headers = {"size": "1"}
    generated = _tar(member, payloads={member.name: payload})
    pax_size = int(generated[124:136].strip(b"\0 ") or b"0", 8)
    member_header_offset = 512 + ((pax_size + 511) // 512) * 512
    uncompressed = _replace_header_field(generated, member_header_offset, 124, 136, b"0")
    with tarfile.open(fileobj=io.BytesIO(uncompressed), mode="r:") as archive:
        parsed = archive.getmember("value")
        assert parsed.size == 1
        assert archive.extractfile(parsed).read() == b"x"

    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        assert staged.members[0].size == 1
        reference = staged.changeset.by_path()["value"].payload
        with staged.lease_regular_payload(reference) as payload_lease:
            assert b"".join(payload_lease.chunks()) == b"x"


def test_pr2_base_fixture_binary_capability_stages_through_the_production_parser(tmp_path: Path) -> None:
    uncompressed = (Path(__file__).parent.parent / "fixtures" / "oci-root" / "base_layer.tar").read_bytes()
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        capability = next(member for member in staged.members if member.path == "cap_file.txt")
        value = dict(capability.xattrs)["security.capability"]
        assert value.encode("latin-1") == b"\x01\0\0\x02\x01" + b"\0" * 15
        reference = staged.changeset.by_path()["cap_file.txt"].payload
        with staged.lease_regular_payload(reference) as payload_lease:
            assert b"".join(payload_lease.chunks()) == b"file with capability"


def test_payload_lease_supports_bounded_file_reads_without_mixing_consumers(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        reference = staged.changeset.by_path()["value"].payload
        with staged.lease_regular_payload(reference) as payload_lease:
            assert payload_lease.read(0) == b""
            assert payload_lease.read(3) == b"pay"
            with pytest.raises(LayerIntakeError, match="single-use"):
                next(payload_lease.chunks())
            assert payload_lease.read(1024) == b"load"
            assert payload_lease.read(1) == b""


def test_staged_emitter_enforces_its_output_limit_before_writing_past_it(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    output = io.BytesIO()

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        with pytest.raises(ArtifactValidationError, match="exceeds its byte limit"):
            staged.emit_overlay_tar(output, max_bytes=1024)
    assert len(output.getvalue()) <= 1024


def test_staged_emitter_preserves_high_bit_capability_bytes(tmp_path: Path) -> None:
    capability = b"\x01\0\0\x02\xff" + b"\0" * 15
    member, payload = _file("capability", b"payload")
    member.pax_headers = {"SCHILY.xattr.security.capability": capability.decode("utf-8", errors="surrogateescape")}
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    output = io.BytesIO()

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        assert (
            dict(staged.changeset.by_path()["capability"].xattrs)["security.capability"].encode("latin-1") == capability
        )
        staged.emit_overlay_tar(output)

    assert capability in output.getvalue()
    assert b"\x01\0\0\x02\xc3\xbf" not in output.getvalue()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="FD-bound packer execution requires Linux")
def test_staged_squashfs_packer_returns_a_path_free_verified_lease(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    packer, packer_digest = _fake_mksquashfs(tmp_path)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        with pack_staged_squashfs(
            staged,
            packer_path=packer,
            expected_packer_sha256=packer_digest,
        ) as packed:
            rendered = repr(packed) + repr(packed.receipt)
            assert os.fspath(tmp_path) not in rendered
            assert not hasattr(packed, "path")
            with pytest.raises(AttributeError):
                packed.receipt = packed.receipt  # type: ignore[misc]
            with pytest.raises(SquashFSPackError, match="cannot be copied"):
                copy(packed)
            with pytest.raises(SquashFSPackError, match="cannot be copied"):
                deepcopy(packed)
            with pytest.raises(TypeError, match="cannot be serialized"):
                pickle.dumps(packed)
            payload_bytes = b"".join(packed.chunks(17))
            receipt = packed.receipt

    assert receipt.policy_id == SQUASHFS_PACK_POLICY_ID
    assert receipt.structural_verifier == SQUASHFS_STRUCTURAL_VERIFIER_ID
    assert receipt.packer_version == "4.7.5"
    assert receipt.packer_sha256 == packer_digest
    assert receipt.image_digest == f"sha256:{hashlib.sha256(payload_bytes).hexdigest()}"
    assert receipt.image_size == len(payload_bytes)
    assert payload_bytes[96:128].hex() == receipt.normalized_tar_digest.removeprefix("sha256:")
    expected_arguments = [
        "-tar",
        "-noappend",
        "-xattrs",
        "-comp",
        "zstd",
        "-Xcompression-level",
        "3",
        "-mkfs-time",
        "0",
        "-processors",
        "1",
        "-no-progress",
        "-root-mode",
        "755",
        "-root-uid",
        "0",
        "-root-gid",
        "0",
        "-root-time",
        "0",
    ]
    assert payload_bytes[128:160] == hashlib.sha256("\0".join(expected_arguments).encode()).digest()


def test_staged_root_arguments_preserve_nondefault_metadata_and_xattr_bytes(tmp_path: Path) -> None:
    capability = b"\x01\0\0\x02\xff" + b"\0" * 15
    root = tarfile.TarInfo(".")
    root.type = tarfile.DIRTYPE
    root.mode = 0o750
    root.uid = 123
    root.gid = 456
    root.mtime = 7
    root.pax_headers = {
        "SCHILY.xattr.security.capability": capability.decode("utf-8", errors="surrogateescape"),
        "SCHILY.xattr.user.note": "한글",
    }
    member, payload = _file("value", b"payload")
    uncompressed = _tar(root, member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        assert oci_packer._root_arguments(staged) == [
            "-root-mode",
            "750",
            "-root-uid",
            "123",
            "-root-gid",
            "456",
            "-root-time",
            "7",
            "-p",
            "/ x security.capability=0sAQAAAv8AAAAAAAAAAAAAAAAAAAA=",
            "-p",
            "/ x user.note=0s7ZWc6riA",
        ]
        with pytest.raises(SquashFSPackError, match="root xattrs exceed"):
            oci_packer._root_arguments(staged, SquashFSPackPolicy(max_root_xattr_bytes=1))


def test_packed_lease_reports_close_failures() -> None:
    class CloseFault:
        def close(self) -> None:
            raise OSError("injected close fault")

    receipt = oci_packer.PackedSquashFSReceipt(
        policy_id=SQUASHFS_PACK_POLICY_ID,
        policy_fingerprint="sha256:" + "0" * 64,
        source_ordinal=0,
        source_diff_id="sha256:" + "1" * 64,
        normalized_tar_digest="sha256:" + "2" * 64,
        normalized_tar_size=10240,
        entries=1,
        packer_version="4.7.5",
        packer_sha256="3" * 64,
        image_digest="sha256:" + "4" * 64,
        image_size=4096,
        structural_verifier=SQUASHFS_STRUCTURAL_VERIFIER_ID,
    )
    lease = oci_packer.LeasedSquashFS(CloseFault(), receipt)  # type: ignore[arg-type]

    failure = lease._close()

    assert isinstance(failure, SquashFSPackError)
    assert "oci-packed-cleanup" in str(failure)
    assert "injected" not in str(failure)


@pytest.mark.parametrize(
    ("behavior", "failure"),
    [
        ("exit", "oci-packer-exit"),
        ("missing", "oci-pack-output-open"),
        ("bad", "oci-pack-output-size|oci-pack-superblock"),
    ],
)
@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="FD-bound packer execution requires Linux")
def test_staged_squashfs_packer_fails_closed_on_worker_output_faults(
    tmp_path: Path,
    behavior: str,
    failure: str,
) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    packer, packer_digest = _fake_mksquashfs(tmp_path, behavior=behavior)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        with pytest.raises(SquashFSPackError, match=failure):
            with pack_staged_squashfs(
                staged,
                packer_path=packer,
                expected_packer_sha256=packer_digest,
            ):
                pass


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="FD-bound packer execution requires Linux")
def test_staged_squashfs_packer_kills_and_reaps_a_timed_out_worker(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    packer, packer_digest = _fake_mksquashfs(tmp_path, behavior="sleep")
    policy = SquashFSPackPolicy(packer_timeout_seconds=0.05, terminate_grace_seconds=0.05)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        with pytest.raises(SquashFSPackError, match="oci-packer-timeout"):
            with pack_staged_squashfs(
                staged,
                packer_path=packer,
                expected_packer_sha256=packer_digest,
                policy=policy,
            ):
                pass


def test_packer_interruption_terminates_and_reaps_the_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class InterruptedProcess:
        pid = 12345

        def __init__(self) -> None:
            self.waits = 0

        def wait(self, timeout: float | None = None) -> int:
            self.waits += 1
            if self.waits == 1:
                raise KeyboardInterrupt
            return 0

    process = InterruptedProcess()
    signals: list[tuple[int, int]] = []
    monkeypatch.setattr(oci_packer.subprocess, "Popen", lambda *_args, **_kwargs: process)
    monkeypatch.setattr(oci_packer.os, "killpg", lambda pid, sig: signals.append((pid, sig)))

    with pytest.raises(KeyboardInterrupt):
        oci_packer._run_pinned(
            1,
            ["-version"],
            cwd_fd=2,
            stdin=oci_packer.subprocess.DEVNULL,
            timeout_seconds=1,
            grace_seconds=1,
        )

    assert process.waits == 2
    assert signals == [(process.pid, oci_packer.signal.SIGTERM)]


@pytest.mark.parametrize("number", [errno.EAGAIN, errno.ENOMEM, errno.EACCES, errno.ENOENT])
@pytest.mark.parametrize("entry", ["pinned", "version", "dependencies"])
def test_packer_process_admission_reports_resource_errno_without_retry(tmp_path, monkeypatch, number, entry):
    packer = tmp_path / "mksquashfs"
    packer.write_bytes(b"packer")
    bound = oci_packer._bind_toolchain_file(packer)
    monkeypatch.setattr(oci_packer, "_bind_toolchain_file", lambda *a: bound)
    calls = []

    def fail(*args, **kwargs):
        calls.append(kwargs)
        raise OSError(number, "/private/host/detail")

    monkeypatch.setattr(oci_packer.subprocess, "run", fail)
    monkeypatch.setattr(oci_packer.subprocess, "Popen", fail)
    monkeypatch.setattr(oci_packer.sys, "platform", "linux")
    if entry == "dependencies":
        monkeypatch.setattr(Path, "is_file", lambda path: True)
    with pytest.raises(SquashFSPackError) as raised:
        if entry == "pinned":
            oci_packer._run_pinned(
                1,
                ["-version"],
                cwd_fd=2,
                stdin=-3,
                timeout_seconds=1,
                grace_seconds=0.1,
                capture_output=True,
                resource_failure_stage="packer-final-spawn",
            )
        elif entry == "version":
            oci_packer.discover_squashfs_toolchain(packer, expected_packer_sha256=bound.digest.removeprefix("sha256:"))
        else:
            oci_packer._discover_dependency_paths(packer)
    expected = (
        "oci-packer-resource"
        if number in {errno.EAGAIN, errno.ENOMEM}
        else {"pinned": "oci-packer-spawn", "version": "oci-packer-version", "dependencies": "oci-packer-toolchain"}[
            entry
        ]
    )
    assert raised.value.code == expected
    assert "/private/host/detail" not in str(raised.value)
    assert len(calls) == 1
    if number in {errno.EAGAIN, errno.ENOMEM}:
        expected_stage = {
            "pinned": "packer-final-spawn",
            "version": "packer-toolchain-version",
            "dependencies": "packer-dependency-inspection",
        }[entry]
        assert raised.value.failure_stage == expected_stage
        assert raised.value.failure_errno == number
    else:
        assert raised.value.failure_stage is None
        assert raised.value.failure_errno is None
    if entry == "pinned":
        assert calls[0]["stdout"].closed


@pytest.mark.parametrize(
    ("entry", "expected_stage"),
    [
        ("dependencies", "packer-dependency-inspection"),
        ("version", "packer-toolchain-version"),
    ],
)
def test_subprocess_run_communication_memoryerror_uses_coarse_operation_without_errno_or_spawn_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: str,
    expected_stage: str,
) -> None:
    packer = tmp_path / "mksquashfs"
    packer.write_bytes(b"packer")
    bound = oci_packer._bind_toolchain_file(packer)
    calls: list[dict[str, object]] = []

    class CommunicatingProcess:
        returncode = None

        def __init__(self, **kwargs) -> None:
            calls.append(kwargs)
            self.killed = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def communicate(self, *_args, **_kwargs):
            raise MemoryError("private-communication-secret")

        def kill(self) -> None:
            self.killed = True

    monkeypatch.setattr(oci_packer, "_bind_toolchain_file", lambda *_args: bound)
    monkeypatch.setattr(oci_packer.subprocess, "Popen", lambda *args, **kwargs: CommunicatingProcess(**kwargs))
    monkeypatch.setattr(oci_packer.sys, "platform", "linux")
    if entry == "dependencies":
        monkeypatch.setattr(Path, "is_file", lambda _path: True)

    with pytest.raises(SquashFSPackError) as raised:
        if entry == "dependencies":
            oci_packer._discover_dependency_paths(packer)
        else:
            oci_packer.discover_squashfs_toolchain(
                packer,
                expected_packer_sha256=bound.digest.removeprefix("sha256:"),
            )

    assert raised.value.code == "oci-packer-resource"
    assert raised.value.failure_stage == expected_stage
    assert raised.value.failure_errno is None
    assert "spawn" not in raised.value.failure_stage
    assert "creation" not in str(raised.value)
    assert "private-communication-secret" not in str(raised.value)
    assert len(calls) == 1


def test_pinned_version_caller_preserves_popen_memoryerror_stage_without_invented_errno(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    packer = tmp_path / "mksquashfs"
    packer.write_bytes(b"packer")
    directory_fd = os.open(tmp_path, os.O_RDONLY)
    packer_fd = os.open(packer, os.O_RDONLY)
    calls: list[dict[str, object]] = []

    def fail(*_args, **kwargs):
        calls.append(kwargs)
        raise MemoryError("private-memory-secret")

    monkeypatch.setattr(oci_packer.subprocess, "Popen", fail)
    try:
        with pytest.raises(SquashFSPackError) as raised:
            oci_packer._packer_version(
                packer_fd,
                directory_fd,
                oci_packer.DEFAULT_SQUASHFS_PACK_POLICY,
            )
    finally:
        os.close(packer_fd)
        os.close(directory_fd)

    assert raised.value.code == "oci-packer-resource"
    assert raised.value.failure_stage == "packer-pinned-version"
    assert raised.value.failure_errno is None
    assert "private-memory-secret" not in str(raised.value)
    assert len(calls) == 1
    assert calls[0]["stdout"].closed


def test_portable_normalized_tar_snapshot_synthesizes_root_and_preserves_payload(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    normalized = io.BytesIO()

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        receipt = staged.emit_overlay_tar(normalized)

    assert receipt.entries == 2
    _assert_single_file_normalized_tar(normalized.getvalue(), member, payload)


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="FD-bound packer caller requires Linux")
def test_pack_staged_caller_assigns_final_popen_stage_without_invented_errno(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    packer, packer_digest = _fake_mksquashfs(tmp_path)
    bound = oci_packer._bind_toolchain_file(packer)
    identity = oci_packer.SquashFSToolchainIdentity("4.7.5", bound.digest, ())
    toolchain = oci_packer.VerifiedSquashFSToolchain(identity, packer.resolve(), ())
    scratch = tmp_path / "worker-scratch"
    scratch.mkdir(mode=0o700)
    execution = SquashFSPackExecution(scratch_root=scratch.resolve(), inherit_process_group=True)
    original_popen = oci_packer.subprocess.Popen
    calls: list[tuple[list[str], dict[str, object]]] = []
    final_fds: tuple[int, ...] = ()

    def popen(*args, **kwargs):
        nonlocal final_fds
        arguments = args[0]
        calls.append((arguments, kwargs))
        if arguments[1:] == ["-version"]:
            return original_popen(*args, **kwargs)
        stdin_fd = kwargs["stdin"].fileno()
        final_fds = (stdin_fd, *kwargs["pass_fds"])
        stdin_stat = os.fstat(stdin_fd)
        assert stdin_stat.st_size <= 64 * 1024
        tar_snapshot = os.pread(stdin_fd, stdin_stat.st_size, 0)
        assert len(tar_snapshot) == stdin_stat.st_size
        _assert_single_file_normalized_tar(tar_snapshot, member, payload)
        assert stdin_stat.st_nlink == 0
        assert kwargs["executable"] == oci_packer._fd_path(kwargs["pass_fds"][0])
        assert kwargs["cwd"] == oci_packer._fd_path(kwargs["pass_fds"][1])
        for fd in kwargs["pass_fds"]:
            os.fstat(fd)
        raise MemoryError("private-memory-secret")

    monkeypatch.setattr(oci_packer, "_discover_dependency_paths", lambda _path, **_kwargs: ())
    monkeypatch.setattr(oci_packer.subprocess, "Popen", popen)
    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        with pytest.raises(SquashFSPackError) as raised:
            with pack_staged_squashfs(
                staged,
                packer_path=packer,
                expected_packer_sha256=packer_digest,
                toolchain=toolchain,
                execution=execution,
            ):
                pytest.fail("final packer spawn unexpectedly succeeded")

    assert raised.value.code == "oci-packer-resource"
    assert raised.value.failure_stage == "packer-final-spawn"
    assert raised.value.failure_errno is None
    assert "private-memory-secret" not in str(raised.value)
    assert len(calls) == 2
    assert calls[0][0][1:] == ["-version"]
    assert calls[1][0][1:3] == ["-", "layer.squashfs"]
    for fd in final_fds:
        with pytest.raises(OSError):
            os.fstat(fd)


def test_supervised_packer_inherits_outer_group_and_terminates_only_child(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class TimedOutProcess:
        pid = 12345

        def __init__(self) -> None:
            self.waits = 0
            self.terminated = 0
            self.killed = 0

        def wait(self, timeout: float | None = None) -> int:
            self.waits += 1
            if self.waits == 1:
                raise oci_packer.subprocess.TimeoutExpired("mksquashfs", timeout)
            return 0

        def terminate(self) -> None:
            self.terminated += 1

        def kill(self) -> None:
            self.killed += 1

    process = TimedOutProcess()
    popen_options: dict[str, object] = {}
    kill_groups: list[tuple[int, int]] = []

    def popen(*_args, **kwargs):
        popen_options.update(kwargs)
        return process

    scratch = tmp_path / "worker"
    scratch.mkdir(mode=0o700)
    execution = SquashFSPackExecution(scratch_root=scratch, inherit_process_group=True)
    monkeypatch.setattr(oci_packer.subprocess, "Popen", popen)
    monkeypatch.setattr(oci_packer.os, "killpg", lambda pid, sig: kill_groups.append((pid, sig)))

    with pytest.raises(SquashFSPackError, match="oci-packer-timeout"):
        oci_packer._run_pinned(
            1,
            ["-version"],
            cwd_fd=2,
            stdin=oci_packer.subprocess.DEVNULL,
            timeout_seconds=1,
            grace_seconds=1,
            execution=execution,
        )

    assert popen_options["start_new_session"] is False
    assert process.terminated == 1
    assert process.killed == 0
    assert kill_groups == []


def test_supervised_packer_execution_requires_owner_private_absolute_scratch(tmp_path: Path) -> None:
    private = tmp_path / "private"
    private.mkdir(mode=0o700)
    assert SquashFSPackExecution(private.resolve(), True).scratch_root == private.resolve()

    unsafe = tmp_path / "unsafe"
    unsafe.mkdir(mode=0o755)
    with pytest.raises(SquashFSPackError, match="unsafe"):
        SquashFSPackExecution(unsafe.resolve(), True)
    with pytest.raises(SquashFSPackError, match="invalid"):
        SquashFSPackExecution(Path("relative"), True)
    with pytest.raises(SquashFSPackError, match="cannot use supervisor scratch"):
        SquashFSPackExecution(private.resolve(), False)


def test_structural_verifier_rejects_missing_required_tables() -> None:
    impossible = struct.pack(
        "<5I6H8Q",
        0x73717368,
        1,
        0,
        131072,
        0,
        1,
        17,
        0,
        1,
        4,
        0,
        0,
        96,
        *([2**64 - 1] * 6),
    )
    impossible += b"\0" * (512 - len(impossible))
    with tempfile.TemporaryFile(mode="w+b") as image:
        image.write(impossible)
        image.flush()
        with pytest.raises(SquashFSPackError, match="required tables"):
            oci_packer._verify_superblock(image.fileno(), len(impossible), len(impossible))


def _structural_squashfs(*, fragments: int, fragment_table_start: int, padding: bytes | None = None) -> bytes:
    bytes_used = 160
    image = struct.pack(
        "<5I6H8Q",
        0x73717368,
        1,
        0,
        131072,
        fragments,
        1,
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
        fragment_table_start,
        2**64 - 1,
    )
    image += b"\0" * (bytes_used - len(image))
    return image + (padding if padding is not None else b"\0" * (512 - bytes_used))


@pytest.mark.parametrize("fragment_table_start", [128, 2**64 - 1])
def test_structural_verifier_accepts_zero_fragments_with_finite_or_sentinel_table(
    fragment_table_start: int,
) -> None:
    payload = _structural_squashfs(fragments=0, fragment_table_start=fragment_table_start)
    with tempfile.TemporaryFile(mode="w+b") as image:
        image.write(payload)
        image.flush()
        oci_packer._verify_superblock(image.fileno(), len(payload), len(payload))


def test_structural_verifier_requires_table_for_positive_fragments() -> None:
    payload = _structural_squashfs(fragments=1, fragment_table_start=2**64 - 1)
    with tempfile.TemporaryFile(mode="w+b") as image:
        image.write(payload)
        image.flush()
        with pytest.raises(SquashFSPackError, match="fragment table accounting"):
            oci_packer._verify_superblock(image.fileno(), len(payload), len(payload))


def test_structural_verifier_accepts_positive_fragments_with_in_range_table() -> None:
    payload = _structural_squashfs(fragments=1, fragment_table_start=128)
    with tempfile.TemporaryFile(mode="w+b") as image:
        image.write(payload)
        image.flush()
        oci_packer._verify_superblock(image.fileno(), len(payload), len(payload))


def test_structural_verifier_rejects_out_of_bounds_zero_fragment_table() -> None:
    payload = _structural_squashfs(fragments=0, fragment_table_start=160)
    with tempfile.TemporaryFile(mode="w+b") as image:
        image.write(payload)
        image.flush()
        with pytest.raises(SquashFSPackError, match="table offset"):
            oci_packer._verify_superblock(image.fileno(), len(payload), len(payload))


def test_structural_verifier_rejects_nonzero_padding() -> None:
    padding = b"\0" * (512 - 161) + b"x"
    payload = _structural_squashfs(fragments=0, fragment_table_start=128, padding=padding)
    with tempfile.TemporaryFile(mode="w+b") as image:
        image.write(payload)
        image.flush()
        with pytest.raises(SquashFSPackError, match="padding is invalid"):
            oci_packer._verify_superblock(image.fileno(), len(payload), len(payload))


def test_squashfs_toolchain_identity_binds_version_executable_and_dependencies() -> None:
    executable = "sha256:" + "1" * 64
    dependency_a = "sha256:" + "2" * 64
    dependency_b = "sha256:" + "3" * 64
    identity = oci_packer.SquashFSToolchainIdentity(
        "4.7.5",
        executable,
        (dependency_b, dependency_a),
    )

    assert identity.dependency_digests == (dependency_a, dependency_b)
    assert identity.fingerprint.startswith("sha256:")
    assert (
        identity.fingerprint
        != oci_packer.SquashFSToolchainIdentity("4.7.6", executable, (dependency_a, dependency_b)).fingerprint
    )
    assert (
        identity.fingerprint
        != oci_packer.SquashFSToolchainIdentity("4.7.5", "sha256:" + "4" * 64, (dependency_a, dependency_b)).fingerprint
    )
    assert (
        identity.fingerprint != oci_packer.SquashFSToolchainIdentity("4.7.5", executable, (dependency_a,)).fingerprint
    )


def test_verified_squashfs_toolchain_rejects_dependency_byte_change(tmp_path: Path, monkeypatch) -> None:
    packer = tmp_path / "mksquashfs"
    dependency = tmp_path / "libcompress.so"
    packer.write_bytes(b"packer-bytes")
    dependency.write_bytes(b"dependency-a")
    packer.chmod(0o500)
    dependency.chmod(0o400)
    executable = oci_packer._bind_toolchain_file(packer)
    binding = oci_packer._bind_toolchain_file(dependency)
    identity = oci_packer.SquashFSToolchainIdentity("4.7.5", executable.digest, (binding.digest,))
    capability = oci_packer.VerifiedSquashFSToolchain(identity, packer.resolve(), (binding,))
    monkeypatch.setattr(oci_packer, "_discover_dependency_paths", lambda _packer, **_kwargs: (dependency.resolve(),))

    capability.verify(packer, executable.digest.removeprefix("sha256:"))
    dependency.chmod(0o600)
    dependency.write_bytes(b"dependency-b")
    dependency.chmod(0o400)

    with pytest.raises(SquashFSPackError, match="dependency bytes changed"):
        capability.verify(packer, executable.digest.removeprefix("sha256:"))


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="toolchain discovery requires Linux")
@pytest.mark.parametrize("expire_after", [0, 1, 2, 3])
def test_discovery_deadline_stops_next_probe_and_never_returns_late_capability(tmp_path, monkeypatch, expire_after):
    from types import SimpleNamespace

    packer = tmp_path / "mksquashfs"
    packer.write_bytes(b"deadline toolchain fixture")
    packer.chmod(0o500)
    clock = SimpleNamespace(now=2.0 if expire_after == 0 else 0.0)
    monkeypatch.setattr(oci_packer, "time", SimpleNamespace(monotonic=lambda: clock.now))
    started = []

    def preparation(argv, **kwargs):
        assert clock.now < 1.0, "preparation subprocess started after the deadline"
        assert 0 < kwargs["timeout"] <= 1.0 - clock.now
        started.append(argv)
        clock.now = 2.0 if len(started) == expire_after else clock.now + 0.2
        stdout = b"mksquashfs version 4.6.1" if "-version" in argv else b"statically linked"
        return oci_packer.subprocess.CompletedProcess(argv, 0, stdout=stdout, stderr=b"")

    monkeypatch.setattr(oci_packer, "run_preparation_tool", preparation)
    with pytest.raises(SquashFSPackError) as raised:
        oci_packer.discover_squashfs_toolchain(
            packer, expected_packer_sha256=hashlib.sha256(packer.read_bytes()).hexdigest(), deadline=1.0
        )
    assert raised.value.code == "oci-packer-timeout"
    assert len(started) == expire_after


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="FD-bound packer execution requires Linux")
def test_staged_squashfs_lease_requires_verified_eof(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    packer, packer_digest = _fake_mksquashfs(tmp_path)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        with pytest.raises(SquashFSPackError, match="oci-packed-incomplete"):
            with pack_staged_squashfs(
                staged,
                packer_path=packer,
                expected_packer_sha256=packer_digest,
            ) as packed:
                next(packed.chunks(1))


def _minimal_layer_tar(layer_kind: str) -> bytes:
    if layer_kind == "empty":
        return _tar()
    directory = tarfile.TarInfo("data")
    directory.type = tarfile.DIRTYPE
    directory.mode = 0o755
    directory.uid = 999
    directory.gid = 1000
    return _tar(directory)


@pytest.mark.parametrize("layer_kind", ["directory-only", "empty"])
def test_minimal_layer_fixture_has_expected_staged_members(tmp_path: Path, layer_kind: str) -> None:
    uncompressed = _minimal_layer_tar(layer_kind)
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        expected_members = [("data", "directory", 0)] if layer_kind == "directory-only" else []
        assert [(item.path, item.kind, item.size) for item in staged.members] == expected_members


def test_large_pax_integer_is_range_checked_before_python_int_conversion(tmp_path: Path) -> None:
    member, payload = _file("value", b"x")
    member.pax_headers = {"uid": "9" * 10_000}
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="exceeds its supported range"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_negative_base_header_numeric_metadata_is_rejected(tmp_path: Path) -> None:
    member, payload = _file("value", b"x")
    uncompressed = _replace_first_header_field(
        _tar(member, payloads={member.name: payload}),
        108,
        116,
        b"-1",
    )
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="negative uid"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_similarly_named_nonreserved_tree_is_allowed(tmp_path: Path) -> None:
    member, payload = _file(".palimpsest-data/value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        assert staged.members[0].path == ".palimpsest-data/value"


def test_whiteout_must_be_an_empty_regular_file_without_control_metadata(tmp_path: Path) -> None:
    marker = tarfile.TarInfo("etc/.wh.value")
    marker.type = tarfile.DIRTYPE
    uncompressed = _tar(marker)
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="oci-whiteout"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


@pytest.mark.parametrize("name", [".wh.", ".wh..", ".wh..wh.foo"])
def test_malformed_whiteout_target_is_rejected(tmp_path: Path, name: str) -> None:
    marker = tarfile.TarInfo(name)
    uncompressed = _tar(marker)
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="oci-whiteout"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_staged_changeset_binds_duplicate_path_to_the_winning_payload_occurrence(tmp_path: Path) -> None:
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        for payload in (b"first", b"second"):
            member, _ = _file("value", payload)
            archive.addfile(member, io.BytesIO(payload))
    uncompressed = output.getvalue()
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        entry = staged.changeset.by_path()["value"]
        assert entry.kind is EntryKind.FILE
        assert isinstance(entry.payload, RegularPayloadRef)
        assert entry.source_ordinal == 1
        assert entry.payload.member_index == 1
        assert entry.payload.size == 6
        assert entry.payload.digest == f"sha256:{hashlib.sha256(b'second').hexdigest()}"
        assert not hasattr(entry.payload, "offset")
        with staged.lease_regular_payload(entry.payload) as payload_lease:
            assert b"".join(payload_lease.chunks(2)) == b"second"


def test_payload_leases_support_reverse_order_without_extra_spools(tmp_path: Path) -> None:
    first, first_payload = _file("first", b"111")
    second, second_payload = _file("second", b"2222")
    uncompressed = _tar(
        first,
        second,
        payloads={first.name: first_payload, second.name: second_payload},
    )
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        entries = staged.changeset.by_path()
        with (
            staged.lease_regular_payload(entries["first"].payload) as first_lease,
            staged.lease_regular_payload(entries["second"].payload) as second_lease,
        ):
            assert b"".join(second_lease.chunks()) == second_payload
            assert b"".join(first_lease.chunks()) == first_payload


def test_payload_reference_and_lease_are_nontransferable_capabilities(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        reference = staged.changeset.by_path()["value"].payload
        assert isinstance(reference, RegularPayloadRef)
        with pytest.raises(LayerIntakeError, match="cannot be copied"):
            copy(reference)
        with pytest.raises(LayerIntakeError, match="cannot be copied"):
            deepcopy(reference)
        with pytest.raises(TypeError, match="cannot be serialized"):
            pickle.dumps(reference)
        forged = RegularPayloadRef(reference.member_index, reference.size, reference.digest)
        with pytest.raises(LayerIntakeError, match="does not belong"):
            with staged.lease_regular_payload(forged):
                pass
        with staged.lease_regular_payload(reference) as payload_lease:
            with pytest.raises(LayerIntakeError, match="cannot be copied"):
                copy(payload_lease)
            with pytest.raises(TypeError, match="cannot be serialized"):
                pickle.dumps(payload_lease)
            assert b"".join(payload_lease.chunks()) == payload


def test_clean_payload_context_requires_complete_consumption(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        reference = staged.changeset.by_path()["value"].payload
        with pytest.raises(LayerIntakeError, match="oci-payload-incomplete"):
            with staged.lease_regular_payload(reference) as payload_lease:
                next(payload_lease.chunks(1))


def test_payload_lease_rehashes_bytes_at_verified_eof(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        reference = staged.changeset.by_path()["value"].payload
        original_pread = os.pread

        def corrupt_pread(fd: int, size: int, offset: int) -> bytes:
            actual = original_pread(fd, size, offset)
            return bytes((actual[0] ^ 1,)) + actual[1:] if actual else actual

        monkeypatch.setattr(oci_converter.os, "pread", corrupt_pread)
        with pytest.raises(LayerIntakeError, match="oci-payload-digest"):
            with staged.lease_regular_payload(reference) as payload_lease:
                b"".join(payload_lease.chunks())


@pytest.mark.parametrize("fault", ["oserror", "short-read"])
def test_payload_read_fault_releases_its_token_and_allows_a_fresh_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with cas.lease_layer(image, 0) as source, stage_layer(source) as staged:
        reference = staged.changeset.by_path()["value"].payload
        original_pread = os.pread

        def faulty_pread(fd: int, size: int, offset: int) -> bytes:
            if fault == "oserror":
                raise OSError("injected payload fault")
            return original_pread(fd, size, offset)[:-1]

        monkeypatch.setattr(oci_converter.os, "pread", faulty_pread)
        with pytest.raises(LayerIntakeError, match="oci-payload-io|oci-payload-short-read"):
            with staged.lease_regular_payload(reference) as payload_lease:
                b"".join(payload_lease.chunks())

        monkeypatch.setattr(oci_converter.os, "pread", original_pread)
        with staged.lease_regular_payload(reference) as retry:
            assert b"".join(retry.chunks()) == payload


def test_outer_stage_close_revokes_an_open_payload_lease(tmp_path: Path) -> None:
    member, payload = _file("value", b"payload")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as source:
        stage_context = stage_layer(source)
        staged = stage_context.__enter__()
        reference = staged.changeset.by_path()["value"].payload
        payload_context = staged.lease_regular_payload(reference)
        payload_lease = payload_context.__enter__()
        stream = payload_lease.chunks(1)
        assert next(stream) == b"p"
        stage_context.__exit__(None, None, None)
        try:
            with pytest.raises(LayerIntakeError, match="oci-stage-closed|oci-payload-revoked") as failure:
                next(stream)
        finally:
            payload_context.__exit__(type(failure.value), failure.value, failure.value.__traceback__)


def test_uncompressed_and_member_limits_fail_at_exact_boundary(tmp_path: Path) -> None:
    first, first_payload = _file("first", b"a")
    second, second_payload = _file("second", b"b")
    uncompressed = _tar(first, second, payloads={"first": first_payload, "second": second_payload})

    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    uncompressed_limit = replace(DEFAULT_LAYER_CONVERSION_LIMITS, max_uncompressed_bytes=len(uncompressed) - 1)
    with pytest.raises(LayerIntakeError, match="oci-uncompressed-limit"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease, limits=uncompressed_limit):
            pass

    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    member_limit = replace(DEFAULT_LAYER_CONVERSION_LIMITS, max_members=1)
    with pytest.raises(LayerIntakeError, match="oci-member-limit"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease, limits=member_limit):
            pass


def test_compression_ratio_and_timeout_are_deterministic(tmp_path: Path) -> None:
    member, payload = _file("zeros", b"\0" * 4096)
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, compressed = _snapshot(tmp_path, uncompressed, OCI_LAYER_GZIP_MEDIA_TYPE)
    ratio = max(1, (len(uncompressed) - 1) // len(compressed))
    limits = replace(DEFAULT_LAYER_CONVERSION_LIMITS, max_compression_ratio=ratio)
    with pytest.raises(LayerIntakeError, match="oci-expansion-limit"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease, limits=limits):
            pass

    ticks = iter((0.0, 0.0, DEFAULT_LAYER_CONVERSION_LIMITS.timeout_seconds + 1))
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with pytest.raises(LayerIntakeError, match="oci-layer-timeout"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease, clock=lambda: next(ticks)):
            pass


def test_ordinary_files_are_not_refused_for_metadata_that_normalization_counts_repeatedly(tmp_path: Path) -> None:
    # 100 files are about 26 KiB of metadata and are charged three times, about 77 KiB.
    limits = replace(DEFAULT_LAYER_CONVERSION_LIMITS, max_total_metadata_bytes=32 * 1024)
    names = [f"f{index:03d}" for index in range(100)]
    files = [_file(name) for name in names]
    cas, image, _ = _snapshot(
        tmp_path, _tar(*(f[0] for f in files), payloads={f[0].name: f[1] for f in files}), OCI_LAYER_MEDIA_TYPE
    )
    with cas.lease_layer(image, 0) as lease, stage_layer(lease, limits=limits) as staged:
        assert staged.receipt.members == 100

    again = [_file("same") for _ in range(300)]
    cas, image, _ = _snapshot(
        tmp_path, _tar(*(f[0] for f in again), payloads={"same": b"payload"}), OCI_LAYER_MEDIA_TYPE
    )
    with pytest.raises(LayerIntakeError, match="oci-changeset-metadata-limit"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease, limits=limits):
            pass


def test_gzip_decoder_emits_only_bounded_python_chunks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    member, payload = _file("zeros", b"\0" * (3 * 1024**2))
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_GZIP_MEDIA_TYPE)
    original = oci_converter._write_uncompressed
    observed: list[int] = []

    def recording_write(*args, **kwargs):
        observed.append(len(args[1]))
        return original(*args, **kwargs)

    monkeypatch.setattr(oci_converter, "_write_uncompressed", recording_write)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease):
        pass
    assert observed
    assert max(observed) <= 1024 * 1024


@pytest.mark.parametrize("source_chunk_size", [1, 511, 512, 64 * 1024])
def test_gzip_header_body_and_trailer_are_chunk_boundary_independent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_chunk_size: int,
) -> None:
    payload = b"".join(hashlib.sha256(index.to_bytes(4, "big")).digest() for index in range(4096))
    member, payload = _file("random", payload)
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_GZIP_MEDIA_TYPE)
    original_chunks = LeasedSourceLayer.chunks

    def split_chunks(self, _chunk_size=1024 * 1024):
        yield from original_chunks(self, source_chunk_size)

    monkeypatch.setattr(LeasedSourceLayer, "chunks", split_chunks)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        assert staged.receipt.diff_id == f"sha256:{hashlib.sha256(uncompressed).hexdigest()}"


def test_concatenated_gzip_is_an_explicit_phase1_unsupported_subset(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    concatenated = gzip.compress(uncompressed, mtime=0) + gzip.compress(b"", mtime=0)
    cas, image, _ = _snapshot(
        tmp_path,
        uncompressed,
        OCI_LAYER_GZIP_MEDIA_TYPE,
        compressed_override=concatenated,
    )
    with pytest.raises(LayerIntakeError, match="oci-gzip-trailing"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass


def test_source_cas_corruption_is_rejected_without_repair(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, compressed = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    target = tmp_path / next(path.name for path in tmp_path.iterdir() if path.name.startswith("cas-"))
    target = target / "blobs" / "sha256" / image.layers[0].descriptor.digest.split(":", 1)[1]
    target.chmod(0o600)
    target.write_bytes(b"x" * len(compressed))
    target.chmod(0o400)

    with pytest.raises(SourceLeaseError, match="descriptor verification"):
        with cas.lease_layer(image, 0) as lease:
            b"".join(lease.chunks())
    assert target.read_bytes() == b"x" * len(compressed)


def test_body_exception_is_not_masked_by_incomplete_source_lease(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)

    with pytest.raises(RuntimeError, match="consumer failed"):
        with cas.lease_layer(image, 0):
            raise RuntimeError("consumer failed")


def test_late_failure_closes_the_private_spool(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(
        tmp_path,
        uncompressed,
        OCI_LAYER_MEDIA_TYPE,
        expected_diff_id="sha256:" + "0" * 64,
    )
    original = oci_converter.tempfile.TemporaryFile
    created = []

    def tracking_temporary_file(*args, **kwargs):
        result = original(*args, **kwargs)
        created.append(result)
        return result

    monkeypatch.setattr(oci_converter.tempfile, "TemporaryFile", tracking_temporary_file)
    with pytest.raises(LayerIntakeError, match="oci-diffid"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass
    assert len(created) == 1
    assert created[0].closed


def test_spool_close_failure_does_not_mask_consumer_exception(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    original = oci_converter.tempfile.TemporaryFile

    class CloseFault:
        def __init__(self):
            self._file = original(mode="w+b")

        def __getattr__(self, name):
            return getattr(self._file, name)

        def close(self) -> None:
            self._file.close()
            raise OSError("injected close failure")

    monkeypatch.setattr(oci_converter.tempfile, "TemporaryFile", lambda mode: CloseFault())
    with pytest.raises(RuntimeError, match="consumer failed"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            raise RuntimeError("consumer failed")


@pytest.mark.parametrize(
    "fault,expected",
    [
        ("write", "oci-spool-io"),
        ("short-write", "oci-spool-io"),
        ("flush", "oci-spool-io"),
        ("fsync", "oci-spool-io"),
        ("pread", "oci-tar-io"),
    ],
)
def test_spool_fault_matrix_is_typed_and_closes_every_temporary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    expected: str,
) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    original_temporary = oci_converter.tempfile.TemporaryFile
    created = []

    class FaultSpool:
        def __init__(self):
            self._file = original_temporary(mode="w+b")

        def __getattr__(self, name):
            return getattr(self._file, name)

        def write(self, value: bytes) -> int:
            if fault == "write":
                raise OSError("injected write failure")
            if fault == "short-write":
                return max(0, len(value) - 1)
            return self._file.write(value)

        def flush(self) -> None:
            if fault == "flush":
                raise OSError("injected flush failure")
            self._file.flush()

    def make_spool(mode: str):
        assert mode == "w+b"
        result = FaultSpool()
        created.append(result)
        return result

    monkeypatch.setattr(oci_converter.tempfile, "TemporaryFile", make_spool)
    if fault == "fsync":
        monkeypatch.setattr(oci_converter.os, "fsync", lambda _fd: (_ for _ in ()).throw(OSError("fsync")))
    if fault == "pread":
        monkeypatch.setattr(
            oci_converter.os,
            "pread",
            lambda _fd, _size, _offset: (_ for _ in ()).throw(OSError("pread")),
        )
    with pytest.raises(LayerIntakeError, match=expected):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass
    assert len(created) == 1
    assert created[0]._file.closed


def test_source_read_interruption_closes_private_spool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    original_chunks = LeasedSourceLayer.chunks
    original_temporary = oci_converter.tempfile.TemporaryFile
    created = []

    def interrupted_chunks(self, chunk_size=1024 * 1024):
        stream = original_chunks(self, chunk_size)
        yield next(stream)
        raise SourceLeaseError("injected source read failure")

    def tracking_temporary_file(mode: str):
        result = original_temporary(mode=mode)
        created.append(result)
        return result

    monkeypatch.setattr(LeasedSourceLayer, "chunks", interrupted_chunks)
    monkeypatch.setattr(oci_converter.tempfile, "TemporaryFile", tracking_temporary_file)
    with pytest.raises(SourceLeaseError, match="injected source read failure"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass
    assert len(created) == 1
    assert created[0].closed


def test_spool_creation_and_staged_read_errors_are_typed_and_path_free(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    original_temporary = oci_converter.tempfile.TemporaryFile
    monkeypatch.setattr(
        oci_converter.tempfile,
        "TemporaryFile",
        lambda mode: (_ for _ in ()).throw(OSError(f"cannot create {tmp_path}/{mode}")),
    )
    with pytest.raises(LayerIntakeError, match="oci-spool-io") as failure:
        with cas.lease_layer(image, 0) as lease, stage_layer(lease):
            pass
    assert os.fspath(tmp_path) not in str(failure.value)

    class ReadFault:
        def __init__(self):
            self._file = original_temporary(mode="w+b")

        def __getattr__(self, name):
            return getattr(self._file, name)

        def read(self, _size: int) -> bytes:
            raise OSError(f"cannot read {tmp_path}")

    monkeypatch.setattr(oci_converter.tempfile, "TemporaryFile", lambda mode: ReadFault())
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        with pytest.raises(LayerIntakeError, match="oci-stage-io") as read_failure:
            next(staged.chunks())
    assert os.fspath(tmp_path) not in str(read_failure.value)


def test_receipts_and_capabilities_do_not_disclose_local_paths(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as staged:
        rendered = repr(lease) + repr(staged) + repr(staged.receipt)
        assert os.fspath(tmp_path) not in rendered
        assert "fileno" not in rendered
        assert not hasattr(staged, "fileno")


def test_foreign_snapshot_cannot_be_leased_from_another_cas(tmp_path: Path) -> None:
    member, payload = _file("value")
    uncompressed = _tar(member, payloads={member.name: payload})
    _, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    other = SourceCAS(tmp_path / "foreign-cas")
    with pytest.raises(ArtifactValidationError, match="different source CAS"):
        with other.lease_layer(image, 0):
            pass


def test_cumulative_checkpoint_cancels_inside_intake_and_revokes_the_spool(tmp_path: Path) -> None:
    member, payload = _file("payload", b"x" * (3 * 1024**2))
    uncompressed = _tar(member, payloads={member.name: payload})
    cas, image, _ = _snapshot(tmp_path, uncompressed, OCI_LAYER_MEDIA_TYPE)
    ticks = 0
    expires = 1_000_000

    def checkpoint() -> None:
        nonlocal ticks
        ticks += 1
        if ticks >= expires:
            raise LayerIntakeError("oci-prefix-timeout", "shared prefix expired")

    with cas.lease_layer(image, 0) as lease, stage_layer(lease, checkpoint=checkpoint) as staged:
        reference = staged.changeset.by_path()["payload"].payload
    # The next layer gets a fresh local intake clock but not a fresh prefix
    # budget. Expire during its actual decompression/hash/scan, before yield.
    expires = ticks + 3
    with pytest.raises(LayerIntakeError, match="oci-prefix-timeout"):
        with cas.lease_layer(image, 0) as lease, stage_layer(lease, checkpoint=checkpoint):
            pytest.fail("expired intake yielded a usable layer")
    with pytest.raises(LayerIntakeError, match="closed"):
        with staged.lease_regular_payload(reference):
            pytest.fail("the prior context retained a payload capability")
    with cas.lease_layer(image, 0) as lease, stage_layer(lease) as replay:
        with replay.lease_regular_payload(replay.changeset.by_path()["payload"].payload) as content:
            assert b"".join(content.chunks()) == payload
