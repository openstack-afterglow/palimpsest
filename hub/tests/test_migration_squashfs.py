from __future__ import annotations

import base64
import gzip
import hashlib
import os
import shutil
import struct
import subprocess
import zlib
from pathlib import Path

import pytest
import zstandard
from palimpsest_local.base_migration import Entry

from palimpsest_hub.services import migration_squashfs as squashfs

_BLOCK = 4096
_NO_ID = 0xFFFFFFFF
_NO_TABLE = 0xFFFFFFFFFFFFFFFF
_RAW_DATA = 1 << 24
_EMPTY_XATTRS = "sha256:44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a"

# mksquashfs zstd image of one empty file carrying user.a=1, with bytes_used overstated.
_XATTR_INDEX_WRONG_LENGTH = (
    "H4sIAAAAAAACA8soLixmYoABCIuNQZDBgYGRgQXItoDKfIbSa6H0ZSidAKUnQOnlUPo/FOgxaGzV/6sQocvIoNTEyvMhkrlq8f/"
    "wUGfNVK7pwSzc/8s5FvqxKmzg753wt2HbDdco0QaYWxiR3JTG0oBsOFcDSDoRpMJQAEUDBxBvRTPgIMMoGAWjYBSMglEwCkbBKBg"
    "Fo2AUjIJRMMIBABFfH6gAEAAA"
)


def bad_xattr_index_image():
    return gzip.decompress(base64.b64decode(_XATTR_INDEX_WRONG_LENGTH))


def _digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _compress(raw: bytes, compressor: int) -> bytes:
    return zstandard.ZstdCompressor().compress(raw) if compressor == 6 else zlib.compress(raw)


def _metadata(raw: bytes, compressor: int, *, compress: bool = True) -> bytes:
    stored = _compress(raw, compressor) if compress else raw
    if len(stored) < len(raw):
        return struct.pack("<H", len(stored)) + stored
    return struct.pack("<H", 0x8000 | len(raw)) + raw


class _Image:
    """Minimal 4.0 fixtures with references into the first block of each stream."""

    def __init__(self, path: Path, *, compressor: int = 6, compress_metadata: bool = True):
        self.path = path
        self.compressor = compressor
        self.compress_metadata = compress_metadata
        self.data = bytearray()
        self.inodes = bytearray()
        self.dirs = bytearray()
        self.attrs = bytearray()
        self.attr_ids = bytearray()
        self.frags = bytearray()
        self.count = 0

    def inode(
        self, kind: int, data: bytes, *, mode: int = 0o644, owner: int = 0, group: int = 0
    ) -> tuple[int, int, int]:
        where = len(self.inodes)
        self.count += 1
        self.inodes += struct.pack("<HHHHII", kind, mode, owner, group, 123, self.count) + data
        return where, self.count, (kind - 1) % 7 + 1

    def directory(
        self,
        rows: list[tuple[bytes, tuple[int, int, int]]],
        *,
        xattr: int = _NO_ID,
        mode: int = 0o755,
        owner: int = 0,
        group: int = 0,
    ) -> tuple[int, int, int]:
        start = len(self.dirs)
        if rows:
            self.dirs += struct.pack("<III", len(rows) - 1, 0, 1)
            for name, (offset, number, kind) in rows:
                self.dirs += struct.pack("<HhHH", offset, number - 1, kind, len(name) - 1) + name
        length = len(self.dirs) - start + 3
        if xattr == _NO_ID:
            body = struct.pack("<IIHHI", 0, 2, length, start, 1)
            return self.inode(1, body, mode=mode, owner=owner, group=group)
        body = struct.pack("<IIIIHHI", 2, length, 0, 1, 0, start, xattr)
        return self.inode(8, body, mode=mode, owner=owner, group=group)

    def file(self, payload: bytes = b"", *, xattr: int = _NO_ID) -> tuple[int, int, int]:
        start = 96 + len(self.data)
        self.data += payload
        descriptors = struct.pack("<I", len(payload) | _RAW_DATA) if payload else b""
        if xattr != _NO_ID:
            body = struct.pack("<QQQIIII", start, len(payload), 0, 1, _NO_ID, 0, xattr)
            return self.inode(9, body + descriptors)
        return self.inode(2, struct.pack("<IIII", start, _NO_ID, 0, len(payload)) + descriptors)

    def xattrs(self, rows: list[tuple[int, bytes, bytes]], *, out_of_line: bool = False) -> int:
        data = bytearray()
        for namespace, name, value in rows:
            if out_of_line:
                pointer = len(self.attrs)
                self.attrs += struct.pack("<I", len(value)) + value
                value = struct.pack("<Q", pointer)
                namespace |= 0x100
            data += struct.pack("<HH", namespace, len(name)) + name + struct.pack("<I", len(value)) + value
        index = len(self.attr_ids) // 16
        self.attr_ids += struct.pack("<QII", len(self.attrs), len(rows), sum(len(name) + 1 for _, name, _ in rows))
        self.attrs += data
        return index

    def finish(
        self, root_ref: int, *, id_count: int = 3, exports: bool = False, gaps: dict[str, int] | None = None
    ) -> Path:
        """Insert zero bytes before named tables to model layout slack the kernel may refuse."""
        gaps = gaps or {}
        image = bytearray(96) + self.data

        def table(data: bytes | bytearray, pointers: list[int] | None = None) -> int:
            offset = len(image)
            for position in range(0, len(data), 8192):
                if pointers is not None:
                    pointers.append(len(image))
                block = bytes(data[position : position + 8192])
                image.extend(_metadata(block, self.compressor, compress=self.compress_metadata))
            return offset

        inode_start = table(self.inodes)
        dir_start = table(self.dirs)
        fragment_records = table(self.frags)
        frag_index = len(image)
        if self.frags:
            image += struct.pack("<Q", fragment_records)
        image += bytes(gaps.get("after-fragment", 0))
        lookup_index = _NO_TABLE
        if exports:
            lookup_pointers = []
            table(bytes(8 * self.count), lookup_pointers)
            image += bytes(gaps.get("lookup", 0))
            lookup_index = len(image)
            image += struct.pack(f"<{len(lookup_pointers)}Q", *lookup_pointers)
            image += bytes(gaps.get("after-lookup", 0))
        id_pointers = []
        table(struct.pack("<III", 0, 503, 720) + bytes(4 * (id_count - 3)), id_pointers)
        image += bytes(gaps.get("id", 0))
        id_index = len(image)
        image += struct.pack(f"<{len(id_pointers)}Q", *id_pointers)
        xattr_index = _NO_TABLE
        if self.attrs:
            start = table(self.attrs)
            xattr_pointers = []
            table(self.attr_ids, xattr_pointers)
            image += bytes(gaps.get("xattr", 0))
            xattr_index = len(image)
            image += struct.pack("<QII", start, len(self.attr_ids) // 16, 0)
            image += struct.pack(f"<{len(xattr_pointers)}Q", *xattr_pointers)
        image[:96] = struct.pack(
            "<5I6H8Q",
            0x73717368,
            self.count,
            99,
            _BLOCK,
            len(self.frags) // 16,
            self.compressor,
            12,
            0x80 if exports else 0,
            id_count,
            4,
            0,
            root_ref,
            len(image),
            id_index,
            xattr_index,
            inode_start,
            dir_start,
            frag_index,
            lookup_index,
        )
        self.path.write_bytes(image)
        return self.path


@pytest.mark.parametrize(
    "compressor,flags,exports",
    [(1, 0, False), (6, 0, False), (6, (1 << 4) | (1 << 7) | (1 << 9), False), (6, 1 << 7, True)],
    ids=["gzip", "zstd", "misleading-table-flags", "unmarked-export-table"],
)
def test_full_payload_as_stored(tmp_path, compressor, flags, exports):
    maker = _Image(tmp_path / "layer.sqfs", compressor=compressor)
    root_attrs = maker.xattrs([(0, b"caf\xc3\xa9", b"\x00\xff"), (2, b"selinux", b"label\0")], out_of_line=True)
    files_attrs = maker.xattrs([(0, b"overlay.opaque", b"y"), (2, b"capability", b"\0\xff")])
    opaque_attrs = maker.xattrs([(1, b"overlay.opaque", b"y")])
    xwhiteout_attrs = maker.xattrs([(1, b"overlay.whiteout", b"")])
    xwhiteout_dir_attrs = maker.xattrs([(1, b"overlay.opaque", b"x")])
    block = b"A" * _BLOCK
    stored = _compress(block, compressor)
    fragment = b"one shared fragment: tail; next file bytes"
    maker.data += stored + fragment
    maker.frags += struct.pack("<QII", 96 + len(stored), len(fragment) | _RAW_DATA, 0)
    tail = b"tail"
    file = maker.inode(
        9,
        struct.pack(
            "<QQQIIIIII", 96, 2 * _BLOCK + len(tail), _BLOCK, 2, 0, fragment.index(tail), files_attrs, len(stored), 0
        ),
        mode=0o4750,
        owner=1,
        group=2,
    )
    newer = maker.file(b"literal")
    symlink = maker.inode(3, struct.pack("<II", 1, 11) + b"../missing!", mode=0o777)
    whiteout = maker.inode(5, struct.pack("<II", 1, 0), mode=0)
    device = maker.inode(4, struct.pack("<II", 1, (259 << 8) | (12345 & 0xFF) | ((12345 & ~0xFF) << 12)))
    fifo = maker.inode(6, struct.pack("<I", 1))
    socket = maker.inode(7, struct.pack("<I", 1))
    empty = maker.file()
    xwhiteout = maker.file(xattr=xwhiteout_attrs)
    marker_dir = maker.directory([(b".wh..wh..opq", empty), (b"child", newer)], owner=1, group=2, mode=0o2750)
    opaque_dir = maker.directory([(b"nested", empty)], xattr=opaque_attrs)
    xwhiteout_dir = maker.directory([(b"hidden", xwhiteout)], xattr=xwhiteout_dir_attrs)
    rows = [
        (b".wh.removed", empty),
        (b"block", device),
        (b"fifo", fifo),
        (b"gone", whiteout),
        (b"hardlink", file),
        (b"legacy-dir", marker_dir),
        (b"link", symlink),
        (b"opaque", opaque_dir),
        (b"socket", socket),
        (b"xwhiteout", xwhiteout_dir),
        ("e\u0301".encode(), file),
        ("é".encode(), newer),
    ]
    root, _, _ = maker.directory(sorted(rows), xattr=root_attrs, mode=0o1750, owner=1, group=2)
    path = maker.finish(root, exports=exports)
    if flags:
        image = bytearray(path.read_bytes())
        (original_flags,) = struct.unpack_from("<H", image, 0x18)
        struct.pack_into("<H", image, 0x18, original_flags ^ flags)
        path.write_bytes(image)

    listing = squashfs.inspect_layer(path)
    expected_root = (0o1750, 503, 720, _digest(b'{"security.selinux":"bGFiZWwA","user.caf\\u00e9":"AP8="}'))
    assert listing.root == squashfs.inspect_root(path) == expected_root
    assert listing.topology_complete and listing.identity_complete and listing.complete and listing.reason is None
    entries = {entry.path: entry for entry in listing.entries}
    assert set(entries) == {
        "removed",
        "block",
        "fifo",
        "gone",
        "hardlink",
        "legacy-dir",
        "legacy-dir/child",
        "link",
        "opaque",
        "opaque/nested",
        "socket",
        "xwhiteout",
        "xwhiteout/hidden",
        "e\u0301",
        "é",
    }
    for name in ("hardlink", "e\u0301"):
        assert entries[name] == Entry(
            name,
            "file",
            0o4750,
            503,
            720,
            2 * _BLOCK + len(tail),
            _digest(block + bytes(_BLOCK) + tail),
            xattrs=_digest(b'{"security.capability":"AP8=","user.overlay.opaque":"eQ=="}'),
        )
    assert entries["é"].content == _digest(b"literal")
    assert entries["opaque/nested"].content == _digest(b"")
    assert entries["legacy-dir"] == Entry("legacy-dir", "dir", 0o2750, 503, 720, opaque=True, xattrs=_EMPTY_XATTRS)
    assert entries["opaque"] == Entry("opaque", "dir", 0o755, opaque=True, xattrs=_EMPTY_XATTRS)
    assert entries["xwhiteout"] == Entry("xwhiteout", "dir", 0o755, xattrs=_EMPTY_XATTRS)
    for name in ("removed", "gone", "xwhiteout/hidden"):
        assert entries[name] == Entry(name, whiteout=True)
    assert entries["link"].link == "../missing!"
    assert entries["block"].link == "259:12345"
    assert entries["fifo"].kind == "fifo"
    assert entries["socket"].kind == "socket"


@pytest.mark.parametrize("compress_metadata", [False, True])
def test_root_xattr_value_crosses_a_metadata_block(tmp_path, compress_metadata):
    maker = _Image(tmp_path / "large-root-xattr.sqfs", compress_metadata=compress_metadata)
    value = b"binary\0" * 1500
    attrs = maker.xattrs([(0, b"record", value)])
    path = maker.finish(maker.directory([], xattr=attrs)[0])
    expected = _digest(b'{"user.record":"' + base64.b64encode(value) + b'"}')
    assert squashfs.inspect_root(path) == (0o755, 0, 0, expected)


def test_empty_root_and_trailing_padding(tmp_path):
    maker = _Image(tmp_path / "empty.sqfs")
    path = maker.finish(maker.directory([], owner=2, group=1)[0])
    with path.open("ab") as image:
        image.write(bytes(512))
    listing = squashfs.inspect_layer(path)
    assert squashfs.inspect_root(path) == listing.root == (0o755, 720, 503, _EMPTY_XATTRS)
    assert listing.entries == () and listing.complete


@pytest.mark.parametrize("exports", [False, True])
@pytest.mark.parametrize("offset_kind", ["directory-start", "past-end"])
def test_zero_fragments_ignore_offset_and_use_next_table(tmp_path, exports, offset_kind):
    maker = _Image(tmp_path / "no-fragments.sqfs", compress_metadata=False)
    root, _, _ = maker.directory([(b"child", maker.file(b"contents"))])
    path = maker.finish(root, exports=exports)
    image = bytearray(path.read_bytes())
    directory_start = struct.unpack_from("<Q", image, 0x48)[0]
    struct.pack_into("<Q", image, 0x50, directory_start if offset_kind == "directory-start" else len(image) + 1)
    path.write_bytes(image)
    listing = squashfs.inspect_layer(path)
    assert listing.complete
    assert [(entry.path, entry.content) for entry in listing.entries] == [("child", _digest(b"contents"))]

    lookup_or_id_index = struct.unpack_from("<Q", image, 0x58 if exports else 0x30)[0]
    next_table = struct.unpack_from("<Q", image, lookup_or_id_index)[0]
    # Extend the raw directory block one byte into the next table.
    struct.pack_into("<H", image, directory_start, 0x8000 | (next_table - directory_start - 1))
    path.write_bytes(image)
    with pytest.raises(squashfs.InspectionError, match="outside its table"):
        squashfs.inspect_root(path)


@pytest.mark.parametrize("length", [0, 1, 2])
@pytest.mark.parametrize("extended", [False, True])
def test_short_directory_length_is_empty(tmp_path, length, extended):
    maker = _Image(tmp_path / "short-dir.sqfs")
    body = (
        struct.pack("<IIIIHHI", 2, length, 0, 1, 0, 0, _NO_ID)
        if extended
        else struct.pack("<IIHHI", 0, 2, length, 0, 1)
    )
    empty = maker.inode(8 if extended else 1, body)
    listing = squashfs.inspect_layer(maker.finish(empty[0]))
    assert listing.complete and listing.entries == ()

    root, _, _ = maker.directory([(b"empty", empty), (b"sibling", maker.file(b"contents"))])
    listing = squashfs.inspect_layer(maker.finish(root))
    assert listing.complete
    assert [(entry.path, entry.kind) for entry in listing.entries] == [("empty", "dir"), ("sibling", "file")]


@pytest.mark.parametrize(
    "namespace,key,value",
    [
        (1, b"overlay.opaque", b"y"),
        (1, b"overlay.redirect", b"/other"),
        (3, b"acl", b"unknown"),
    ],
)
def test_root_attributes_are_required_and_unacknowledgeable(tmp_path, namespace, key, value):
    maker = _Image(tmp_path / "root-attrs.sqfs")
    attrs = maker.xattrs([(namespace, key, value)])
    path = maker.finish(maker.directory([], xattr=attrs)[0])
    for inspect in (squashfs.inspect_root, squashfs.inspect_layer):
        with pytest.raises(squashfs.InspectionError, match="root"):
            inspect(path)


def test_root_legacy_opaque_marker_is_hard_even_if_entry_budget_zero(tmp_path, monkeypatch):
    maker = _Image(tmp_path / "opaque-root.sqfs")
    path = maker.finish(maker.directory([(b".wh..wh..opq", maker.file())])[0])
    monkeypatch.setattr(squashfs, "_MAX_ENTRIES", 0)
    with pytest.raises(squashfs.InspectionError, match="root opacity"):
        squashfs.inspect_layer(path)


def test_root_scan_is_independent_of_nonroot_inode_validation(tmp_path):
    maker = _Image(tmp_path / "invalid-nonroot.sqfs")
    offset, number, _ = maker.file()
    path = maker.finish(maker.directory([(b"wrong-kind", (offset, number, 3))])[0])
    assert squashfs.inspect_root(path) == (0o755, 0, 0, _EMPTY_XATTRS)
    with pytest.raises(squashfs.InspectionError, match="disagrees with inode"):
        squashfs.inspect_layer(path)


@pytest.mark.parametrize("name", [b"\xff", b"/abs", b"a\0b", b"..", b"."])
def test_invalid_names_are_hard_errors(tmp_path, name):
    maker = _Image(tmp_path / "invalid-name.sqfs")
    path = maker.finish(maker.directory([(name, maker.file())])[0])
    with pytest.raises(squashfs.InspectionError, match="UTF-8|NUL|name"):
        squashfs.inspect_layer(path)


def test_invalid_link_is_not_skipped_or_followed(tmp_path):
    maker = _Image(tmp_path / "invalid-link.sqfs")
    link = maker.inode(3, struct.pack("<II", 1, 1) + b"\xff")
    path = maker.finish(maker.directory([(b"link", link)])[0])
    with pytest.raises(squashfs.InspectionError, match="strict UTF-8"):
        squashfs.inspect_layer(path)


def test_duplicate_after_translation_is_hard(tmp_path):
    maker = _Image(tmp_path / "duplicate.sqfs")
    marker = maker.file()
    victim = maker.file(b"payload")
    path = maker.finish(maker.directory([(b".wh.target", marker), (b"target", victim)])[0])
    with pytest.raises(squashfs.InspectionError, match="duplicate SquashFS path"):
        squashfs.inspect_layer(path)


def test_directory_cycle_is_hard(tmp_path):
    maker = _Image(tmp_path / "cycle.sqfs")
    root = maker.directory([(b"cycle", (0, 1, 1))])
    path = maker.finish(root[0])
    assert squashfs.inspect_root(path) == (0o755, 0, 0, _EMPTY_XATTRS)
    with pytest.raises(squashfs.InspectionError, match="cyclic or multiply linked"):
        squashfs.inspect_layer(path)


def test_marker_with_payload_is_not_a_whiteout(tmp_path):
    maker = _Image(tmp_path / "nonempty-marker.sqfs")
    path = maker.finish(maker.directory([(b".wh.target", maker.file(b"contradiction"))])[0])
    with pytest.raises(squashfs.InspectionError, match="malformed SquashFS whiteout marker"):
        squashfs.inspect_layer(path)


def test_unsupported_nonroot_control_never_looks_like_a_normal_directory(tmp_path):
    maker = _Image(tmp_path / "redirect.sqfs")
    attrs = maker.xattrs([(1, b"overlay.redirect", b"/other")])
    subtree = maker.directory([], xattr=attrs)
    path = maker.finish(maker.directory([(b"redirected", subtree)])[0])
    listing = squashfs.inspect_layer(path)
    assert listing.root == (0o755, 0, 0, _EMPTY_XATTRS)
    assert not listing.topology_complete and not listing.identity_complete and not listing.complete
    assert listing.entries == () and listing.reason == "overlay-control-unsupported"


def test_unsupported_nonroot_xattr_namespace_retains_topology(tmp_path):
    maker = _Image(tmp_path / "attrs.sqfs")
    attrs = maker.xattrs([(3, b"unknown", b"value")])
    path = maker.finish(maker.directory([(b"file", maker.file(b"value", xattr=attrs))])[0])
    listing = squashfs.inspect_layer(path)
    assert listing.topology_complete and not listing.identity_complete and not listing.complete
    assert listing.entries == (Entry("file", "file", 0o644, size=5, content=_digest(b"value")),)
    assert listing.reason == "xattr-namespace-unsupported"


def test_content_budget_does_not_report_known_absence(tmp_path, monkeypatch):
    maker = _Image(tmp_path / "file-limit.sqfs")
    path = maker.finish(maker.directory([(b"big", maker.file(b"bytes")), (b"small", maker.file(b"a"))])[0])
    monkeypatch.setattr(squashfs, "_MAX_CONTENT_BYTES", 1)
    listing = squashfs.inspect_layer(path)
    assert listing.topology_complete and not listing.identity_complete and not listing.complete
    assert listing.reason == "inspection-content-limit"
    assert [(entry.path, entry.size, entry.content, entry.xattrs) for entry in listing.entries] == [
        ("big", 5, None, _EMPTY_XATTRS),
        ("small", 1, _digest(b"a"), _EMPTY_XATTRS),
    ]


def test_nonroot_name_budget_vs_root_admission_budget(tmp_path, monkeypatch):
    maker = _Image(tmp_path / "entry-limit.sqfs")
    path = maker.finish(maker.directory([(b"file", maker.file())])[0])
    monkeypatch.setattr(squashfs, "_MAX_ENTRIES", 0)
    listing = squashfs.inspect_layer(path)
    assert listing.root == (0o755, 0, 0, _EMPTY_XATTRS)
    assert listing.entries == () and not listing.topology_complete and not listing.identity_complete
    assert listing.reason == "inspection-entry-limit"
    monkeypatch.setattr(squashfs, "_MAX_ROOT_NAMES", 0)
    with pytest.raises(squashfs.InspectionError, match="root admission unavailable"):
        squashfs.inspect_layer(path)


def test_expanded_data_limit_is_independent_of_compressed_reads(tmp_path, monkeypatch):
    maker = _Image(tmp_path / "expanded-limit.sqfs")
    data = b"B" * _BLOCK
    compressed = _compress(data, 6)
    maker.data += compressed
    node = maker.inode(2, struct.pack("<IIIII", 96, _NO_ID, 0, len(data), len(compressed)))
    path = maker.finish(maker.directory([(b"file", node)])[0])
    monkeypatch.setattr(squashfs, "_MAX_EXPANDED_BYTES", 200)
    assert squashfs.inspect_root(path) == (0o755, 0, 0, _EMPTY_XATTRS)
    listing = squashfs.inspect_layer(path)
    assert not listing.topology_complete and not listing.identity_complete
    assert listing.entries == () and listing.reason == "inspection-expanded-limit"


@pytest.mark.parametrize("compressor", [1, 6], ids=["gzip", "zstd"])
def test_compressed_data_overrun_is_hard_not_acknowledgeable(tmp_path, compressor):
    maker = _Image(tmp_path / "overrun.sqfs", compressor=compressor)
    payload = _compress(b"X" * (_BLOCK + 1), compressor)
    maker.data += payload
    node = maker.inode(2, struct.pack("<IIIII", 96, _NO_ID, 0, _BLOCK, len(payload)))
    path = maker.finish(maker.directory([(b"oversized", node)])[0])
    with pytest.raises(squashfs.InspectionError, match="compressed|block|frame"):
        squashfs.inspect_layer(path)


def test_reject_unsupported_compression_and_truncated_superblock(tmp_path):
    maker = _Image(tmp_path / "unsupported.sqfs", compressor=4)
    path = maker.finish(maker.directory([])[0])
    with pytest.raises(squashfs.InspectionError, match="unsupported SquashFS compressor"):
        squashfs.inspect_layer(path)
    path.write_bytes(b"hsqs")
    with pytest.raises(squashfs.InspectionError, match="outside its table or payload"):
        squashfs.inspect_layer(path)


def test_real_xattr_index_must_end_at_bytes_used(tmp_path):
    invalid = bad_xattr_index_image()
    path = tmp_path / "xattr-index-length.sqfs"
    path.write_bytes(invalid)
    with pytest.raises(squashfs.InspectionError, match="index table length"):
        squashfs.inspect_root(path)
    image = bytearray(invalid)
    struct.pack_into("<Q", image, 40, 235)
    path.write_bytes(image)
    assert squashfs.inspect_layer(path).complete


@pytest.mark.parametrize("with_xattrs", [False, True])
def test_id_index_must_end_at_the_next_table(tmp_path, with_xattrs):
    maker = _Image(tmp_path / "id-index-length.sqfs", compress_metadata=False)
    if with_xattrs:
        maker.xattrs([(0, b"a", b"1")])
    root, _, _ = maker.directory([])
    path = maker.finish(root)
    assert squashfs.inspect_root(path)[1:3] == (0, 0)
    image = bytearray(path.read_bytes())
    if with_xattrs:
        (xattr_table,) = struct.unpack_from("<Q", image, 56)
        (xattr_start,) = struct.unpack_from("<Q", image, xattr_table)
        struct.pack_into("<Q", image, xattr_table, xattr_start + 1)
    else:
        struct.pack_into("<Q", image, 40, len(image) + 1)
        image.append(0)
    path.write_bytes(image)
    with pytest.raises(squashfs.InspectionError, match="index table length"):
        squashfs.inspect_root(path)


@pytest.mark.parametrize("table", ["id", "xattr"])
@pytest.mark.parametrize("violation", ["repeated", "decreasing", "gap", "table-start"])
def test_every_index_pointer_must_fit_the_metadata_sequence(tmp_path, table, violation):
    maker = _Image(tmp_path / "index-pointers.sqfs", compress_metadata=False)
    if table == "xattr":
        for _ in range(1025):
            maker.xattrs([(0, b"a", b"1")])
    root, _, _ = maker.directory([])
    path = maker.finish(root, id_count=4097 if table == "id" else 3)
    assert squashfs.inspect_layer(path).complete

    image = bytearray(path.read_bytes())
    (start,) = struct.unpack_from("<Q", image, 48 if table == "id" else 56)
    index = start if table == "id" else start + 16
    _, previous, last = struct.unpack_from("<QQQ", image, index)
    assert last - previous == 8194
    bad = {"repeated": previous, "decreasing": previous - 1, "gap": last + 1, "table-start": start}
    struct.pack_into("<Q", image, index + 16, bad[violation])
    path.write_bytes(image)
    with pytest.raises(squashfs.InspectionError, match="index pointer"):
        squashfs.inspect_root(path)


def _gap_image(tmp_path, table: str, gap: int = 0, **extra) -> Path:
    maker = _Image(tmp_path / f"{table}-{gap}-{sorted(extra)}.sqfs", compress_metadata=False)
    if table == "xattr":
        maker.xattrs([(0, b"a", b"1")])
    root, _, _ = maker.directory([])
    return maker.finish(root, exports=table in ("lookup", "after-lookup", "after-fragment"), gaps={table: gap})


def _tail_distance(path: Path, table: str) -> int:
    image = path.read_bytes()
    start = struct.unpack_from("<Q", image, {"id": 48, "xattr": 56, "lookup": 88}[table])[0]
    index = start + (16 if table == "xattr" else 0)
    return start - struct.unpack_from("<Q", image, index)[0]


@pytest.mark.parametrize("table", ["id", "xattr", "lookup"])
def test_last_index_pointer_must_be_within_one_metadata_block_of_its_table(tmp_path, table):
    distance = _tail_distance(_gap_image(tmp_path, table), table)
    allowed = _gap_image(tmp_path, table, 8194 - distance)
    assert _tail_distance(allowed, table) == 8194
    assert squashfs.inspect_layer(allowed).complete
    refused = _gap_image(tmp_path, table, 8195 - distance)
    with pytest.raises(squashfs.InspectionError, match="index pointer"):
        squashfs.inspect_root(refused)
    with pytest.raises(squashfs.InspectionError, match="index pointer"):
        squashfs.inspect_root(_gap_image(tmp_path, table, 8194, minimized=True))


def test_lookup_index_must_end_at_id_metadata_but_fragment_index_may_have_slack(tmp_path):
    assert squashfs.inspect_layer(_gap_image(tmp_path, "after-lookup")).complete
    with pytest.raises(squashfs.InspectionError, match="index table length"):
        squashfs.inspect_root(_gap_image(tmp_path, "after-lookup", 8))
    assert squashfs.inspect_layer(_gap_image(tmp_path, "after-fragment", 8)).complete


def test_mksquashfs_zero_fragments_with_unused_offset(tmp_path):
    pack, unpack = shutil.which("mksquashfs"), shutil.which("unsquashfs")
    if not pack or not unpack:
        pytest.skip("optional mksquashfs and unsquashfs CLIs not installed")
    source = tmp_path / "source"
    source.mkdir()
    content = b"real image\n"
    (source / "file").write_bytes(content)
    path = tmp_path / "real.sqfs"
    subprocess.run(
        [
            pack,
            str(source),
            str(path),
            "-noI",
            "-noD",
            "-no-fragments",
            "-no-exports",
            "-no-xattrs",
            "-no-progress",
            "-processors",
            "1",
        ],
        check=True,
        timeout=10,
        capture_output=True,
    )
    expected = squashfs.inspect_layer(path)
    assert expected.complete
    image = bytearray(path.read_bytes())
    directory_start, fragment_table = struct.unpack_from("<QQ", image, 0x48)
    assert fragment_table != directory_start
    struct.pack_into("<Q", image, 0x50, directory_start)
    path.write_bytes(image)
    independently_read = subprocess.run(
        [unpack, "-processors", "1", "-cat", str(path), "file"],
        check=True,
        timeout=10,
        capture_output=True,
    )
    assert independently_read.stdout == content
    assert squashfs.inspect_layer(path) == expected


def test_mksquashfs_metadata_crosses_blocks(tmp_path):
    tool = shutil.which("mksquashfs")
    if tool is None:
        pytest.skip("optional mksquashfs CLI not installed; handcrafted fixtures exercise the portable reader")
    source = tmp_path / "source"
    indexed = source / "indexed"
    indexed.mkdir(parents=True)
    content = b"abcde" * 1800
    original = source / "data"
    original.write_bytes(content)
    (source / "first-dir").mkdir()
    (source / "first-dir" / "item").write_bytes(b"a")
    for index in range(900):
        os.link(original, indexed / f"name-{index:04}-suffix")
    path = tmp_path / "real.sqfs"
    subprocess.run(
        [
            tool,
            str(source),
            str(path),
            "-comp",
            "zstd",
            "-b",
            "4096",
            "-noappend",
            "-no-xattrs",
            "-no-progress",
            "-processors",
            "1",
            "-always-use-fragments",
        ],
        check=True,
        timeout=10,
        capture_output=True,
    )
    listing = squashfs.inspect_layer(path)
    assert listing.complete
    entries = {entry.path: entry for entry in listing.entries}
    assert len(entries) == 904
    content_digest = _digest(content)
    assert entries["data"].content == content_digest
    assert all(entries[f"indexed/name-{index:04}-suffix"].content == content_digest for index in range(900))
    assert entries["first-dir/item"].content == _digest(b"a")
