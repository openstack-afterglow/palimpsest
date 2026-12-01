"""Read exact SquashFS 4.0 layer records without mounting or extracting them.

Palimpsest packs zstd; standard gzip images are also readable. Other compressors
and unknown superblock features cannot admit a root. These bounds are per
verified file; the caller owns verification, isolation and aggregate budgets.
"""

from __future__ import annotations

import base64
import hashlib
import os
import stat
import struct
import time
import zlib
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

import zstandard
from palimpsest_local.base_migration import Entry, MigrationInputError, report_digest

READER_VERSION = "palimpsest.squashfs-layer-listing.v3"

_SUPER = struct.Struct("<5I6H8Q")
_MAGIC = 0x73717368
_NO_TABLE = (1 << 64) - 1
_NO_INDEX = (1 << 32) - 1
_META_BYTES = 8192
_UNCOMPRESSED_DATA = 1 << 24
_XATTR_OOL = 1 << 8
_XATTR_PREFIXES = ("user.", "trusted.", "security.")  # SquashFS 4.0 on Linux
_EMPTY_XATTRS = report_digest({})
_KINDS = ("dir", "file", "symlink", "block", "char", "fifo", "socket")
_OPAQUE_MARKER = ".wh..wh..opq"
_MAX_SECONDS = 30
_MAX_READ_BYTES = 2 << 30
_MAX_EXPANDED_BYTES = 2 << 30
_MAX_CONTENT_BYTES = 2 << 30
_MAX_ENTRIES = 250_000  # Secondary cap; the listing budget is normally exhausted first.
_MAX_ROOT_NAMES = 250_000  # Root admission must rule out a legacy opaque marker.
_MAX_PATH_BYTES = 4096
# Charged per visited path at 256 + 4 * UTF-8 bytes (about 116,000 paths at 8 bytes each).
_MAX_LIST_BYTES = 32 << 20
_MAX_DEPTH = 64
_MAX_XATTRS_PER_INODE = 1024
_MAX_XATTR_VALUE_BYTES = 65536
_MAX_XATTR_WORK_BYTES = 32 << 20


class InspectionError(ValueError):
    """The payload is invalid or its root cannot be positively admitted."""


@dataclass(frozen=True, slots=True)
class LayerListing:
    entries: tuple[Entry, ...]
    root: tuple[int, int, int, str]
    topology_complete: bool
    identity_complete: bool
    reason: str | None = None

    @property
    def complete(self) -> bool:
        return self.topology_complete and self.identity_complete


class _Unavailable(Exception):
    """A budget or unsupported feature prevented further observation."""


@dataclass(frozen=True, slots=True)
class _Index:
    start: int
    data_start: int
    count: int
    width: int


class _Cursor:
    """SquashFS references encode a compressed block address and inner offset."""

    def __init__(self, reader: _Reader, table: int, end: int, reference: int):
        self.reader = reader
        self.position = table + (reference >> 16)
        self.offset = reference & 0xFFFF
        self.end = end
        self.block, self.following = reader.metadata(self.position, end)
        if self.offset >= len(self.block):
            raise InspectionError("invalid SquashFS metadata offset")

    def take(self, size: int) -> bytes:
        offset = self.offset
        end = offset + size
        if end <= len(self.block):
            self.offset = end
            return self.block[offset:end]
        pieces = [self.block[offset:]]
        size -= len(pieces[0])
        while size:
            if len(self.block) != _META_BYTES:
                raise InspectionError("SquashFS record crosses a short metadata block")
            self.position = self.following
            self.block, self.following = self.reader.metadata(self.position, self.end)
            self.offset = min(size, len(self.block))
            pieces.append(self.block[: self.offset])
            size -= self.offset
        return b"".join(pieces)

    def unpack(self, layout: str) -> tuple:
        return struct.unpack(layout, self.take(struct.calcsize(layout)))


@dataclass(frozen=True, slots=True)
class _Directory:
    reference: int
    size: int
    indexes: tuple[tuple[int, int, str], ...] = ()


@dataclass(frozen=True, slots=True)
class _Inode:
    number: int
    kind: str
    mode: int
    uid: int
    gid: int
    size: int = 0
    link: str = ""
    xattrs: str | None = _EMPTY_XATTRS
    opaque: str = ""
    xwhiteout: bool = False
    content: str | None = None
    directory: _Directory | None = None


class _Reader:
    def __init__(self, fd: int, size: int):
        self.fd = fd
        self.end = size
        self.deadline = time.monotonic() + _MAX_SECONDS
        self.read_bytes = self.content_bytes = self.xattr_work = self.list_bytes = 0
        self.expanded_bytes = 0
        self.reason: str | None = None
        self._blocks: OrderedDict[tuple[int, int], tuple[bytes, int]] = OrderedDict()
        self._last_fragment: tuple[int, bytes] | None = None
        self._inode_cache: OrderedDict[int, _Inode] = OrderedDict()
        self._inode_refs: dict[int, int] = {}
        self._id_cache: dict[int, int] = {}
        self._zeroes: bytes | None = None
        self._directories: set[int] = set()
        self._paths: set[str] = set()
        self.entries: list[Entry] = []
        (
            magic,
            self.inodes,
            _,
            self.block_size,
            fragments,
            self.compressor,
            block_log,
            flags,
            ids,
            major,
            minor,
            self.root_ref,
            used,
            id_table,
            xattr_table,
            self.inode_table,
            self.directory_table,
            fragment_table,
            export_table,
        ) = _SUPER.unpack(self.read(0, _SUPER.size, size))
        if magic != _MAGIC or (major, minor) != (4, 0):
            raise InspectionError("unsupported SquashFS format")
        if self.compressor not in (1, 6):
            raise InspectionError("unsupported SquashFS compressor")
        self._zstd = zstandard.ZstdDecompressor() if self.compressor == 6 else None
        if flags & ~0xFFB:  # Bit 2 is the obsolete check-byte feature.
            raise InspectionError("unsupported SquashFS superblock flags")
        if not (12 <= block_log <= 20 and self.block_size == 1 << block_log and ids and self.inodes):
            raise InspectionError("invalid SquashFS superblock counts")
        if not _SUPER.size <= self.inode_table < self.directory_table <= id_table < used <= size:
            raise InspectionError("invalid SquashFS table boundaries")
        self.end = used
        self.data_start = _SUPER.size
        if flags & (1 << 10):
            _, self.data_start = self.metadata(_SUPER.size, self.inode_table)
        self.xattr_index = None
        after_ids = used
        if xattr_table != _NO_TABLE:
            if not id_table < xattr_table < used or flags & (1 << 9):
                raise InspectionError("invalid SquashFS xattr table")
            xattr_start, count, _ = struct.unpack("<QII", self.read(xattr_table, 16, used))
            self.xattr_index = self.index(
                xattr_table, count, 16, xattr_start, used, exact=True, header_size=16, kernel_tail=True
            )
            if not id_table < xattr_start < self.xattr_index.data_start < xattr_table:
                raise InspectionError("invalid SquashFS xattr boundaries")
            self.xattr_start = after_ids = xattr_start
        # With xattrs, the ID index ends at the xattr metadata, not at the later xattr header.
        self.ids = self.index(id_table, ids, 4, self.directory_table, after_ids, exact=True, kernel_tail=True)
        boundary = self.ids.data_start
        if bool(flags & (1 << 7)) != (export_table != _NO_TABLE):
            raise InspectionError("invalid SquashFS export table")
        if export_table != _NO_TABLE:
            # The kernel requires the lookup index to end exactly at the first ID metadata block.
            boundary = self.index(
                export_table, self.inodes, 8, self.directory_table, boundary, exact=True, kernel_tail=True
            ).data_start
        self.fragments = None
        if fragments:
            if flags & (1 << 4):
                raise InspectionError("invalid SquashFS fragment count")
            self.fragments = self.index(fragment_table, fragments, 16, self.directory_table, boundary)
            boundary = self.fragments.data_start
        elif fragment_table != _NO_TABLE:
            if not self.directory_table <= fragment_table <= boundary:
                raise InspectionError("invalid empty SquashFS fragment table")
            boundary = fragment_table
        self.directory_end = boundary

    def checkpoint(self) -> None:
        if time.monotonic() >= self.deadline:
            raise _Unavailable("inspection-time-limit")

    def read(self, offset: int, size: int, end: int) -> bytes:
        self.checkpoint()
        if offset < 0 or size < 0 or not offset + size <= end <= self.end:
            raise InspectionError("SquashFS read outside its table or payload")
        self.read_bytes += size
        if self.read_bytes > _MAX_READ_BYTES:
            raise _Unavailable("inspection-read-limit")
        raw = os.pread(self.fd, size, offset)
        if len(raw) != size:
            raise InspectionError("truncated SquashFS payload")
        return raw

    def expand(self, raw: bytes, capacity: int) -> bytes:
        try:
            if self._zstd is not None:
                if not raw.startswith(b"\x28\xb5\x2f\xfd"):
                    raise InspectionError("invalid SquashFS zstd frame")
                params = zstandard.get_frame_parameters(raw)
                if (
                    params.window_size > max(_META_BYTES, self.block_size)
                    or (params.content_size != zstandard.CONTENTSIZE_UNKNOWN and params.content_size > capacity)
                    or params.dict_id != 0
                ):
                    raise InspectionError("invalid SquashFS zstd frame bounds")
                output = self._zstd.decompress(raw, max_output_size=capacity, allow_extra_data=False)
            else:
                decoder = zlib.decompressobj()
                output = decoder.decompress(raw, capacity + 1)
                if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
                    raise InspectionError("invalid SquashFS gzip block")
        except (zstandard.ZstdError, zlib.error) as exc:
            raise InspectionError("invalid SquashFS compressed block") from exc
        if not 0 < len(output) <= capacity:
            raise InspectionError("invalid SquashFS expanded block size")
        return output

    def charge_expanded(self, size: int) -> None:
        self.expanded_bytes += size
        if self.expanded_bytes > _MAX_EXPANDED_BYTES:
            raise _Unavailable("inspection-expanded-limit")

    def metadata(self, offset: int, end: int) -> tuple[bytes, int]:
        key = (offset, end)
        if key in self._blocks:
            self._blocks.move_to_end(key)
            return self._blocks[key]
        (header,) = struct.unpack("<H", self.read(offset, 2, end))
        size = header & 0x7FFF
        if not 0 < size <= _META_BYTES:
            raise InspectionError("invalid SquashFS metadata block size")
        raw = self.read(offset + 2, size, end)
        block = raw if header & 0x8000 else self.expand(raw, _META_BYTES)
        self.charge_expanded(len(block))
        value = (block, offset + 2 + size)
        self._blocks[key] = value
        if len(self._blocks) > 128:
            self._blocks.popitem(last=False)
        return value

    def index(
        self,
        table_start: int,
        count: int,
        width: int,
        lower: int,
        upper: int,
        *,
        exact: bool = False,
        header_size: int = 0,
        kernel_tail: bool = False,
    ) -> _Index:
        start = table_start + header_size
        size = ((count * width + _META_BYTES - 1) // _META_BYTES) * 8
        end = start + size
        if not count or not lower <= table_start or end > upper or (exact and end != upper):
            raise InspectionError("invalid SquashFS index table length")
        (first,) = struct.unpack("<Q", self.read(start, 8, end))
        if not lower <= first < table_start:
            raise InspectionError("invalid SquashFS index pointer")
        previous = first
        for offset in range(start + 8, end, _META_BYTES):
            raw = self.read(offset, min(_META_BYTES, end - offset), end)
            for (pointer,) in struct.iter_unpack("<Q", raw):
                if not 0 < pointer - previous <= _META_BYTES + 2 or pointer >= table_start:
                    raise InspectionError("invalid SquashFS index pointer")
                previous = pointer
        # Linux id/xattr/export loaders cap the last metadata block's distance from the index too.
        if kernel_tail and table_start - previous > _META_BYTES + 2:
            raise InspectionError("invalid SquashFS index pointer")
        return _Index(start, first, count, width)

    def indexed(self, table: _Index, index: int, layout: str) -> tuple:
        if index >= table.count:
            raise InspectionError("invalid SquashFS record index")
        block, offset = divmod(index * table.width, _META_BYTES)
        (pointer,) = struct.unpack("<Q", self.read(table.start + block * 8, 8, self.end))
        if not table.data_start <= pointer < table.start:
            raise InspectionError("invalid SquashFS index pointer")
        data, _ = self.metadata(pointer, table.start)
        if offset + table.width > len(data):
            raise InspectionError("truncated SquashFS index records")
        return struct.unpack_from(layout, data, offset)

    def xattrs(self, index: int) -> tuple[str | None, str, bool]:
        if index == _NO_INDEX:
            return _EMPTY_XATTRS, "", False
        if self.xattr_index is None:
            raise InspectionError("SquashFS inode has no xattr table")
        reference, count, _ = self.indexed(self.xattr_index, index, "<QII")
        if not count:
            raise InspectionError("empty SquashFS xattr set reference")
        if count > _MAX_XATTRS_PER_INODE:
            raise _Unavailable("inspection-xattr-limit")
        # A reference points into the xattr data stream, not the xattr ID stream.
        cursor = _Cursor(self, self.xattr_start, self.xattr_index.data_start, reference)
        values: dict[str, str] = {}
        names: set[tuple[int, str]] = set()
        opaque = ""
        xwhiteout = False
        known = True
        for _ in range(count):
            self.checkpoint()
            kind, length = cursor.unpack("<HH")
            if kind & ~0x1FF:
                raise _Unavailable("xattr-encoding-unsupported")
            namespace = kind & 0xFF
            if not 0 < length <= 255:
                raise InspectionError("invalid SquashFS xattr name length")
            suffix = _text(cursor.take(length))
            if (namespace, suffix) in names:
                raise InspectionError("duplicate SquashFS xattr")
            names.add((namespace, suffix))
            (length,) = cursor.unpack("<I")
            value_cursor = cursor
            if kind & _XATTR_OOL:
                if length != 8:
                    raise InspectionError("invalid SquashFS out-of-line xattr reference")
                (pointer,) = cursor.unpack("<Q")
                value_cursor = _Cursor(self, self.xattr_start, self.xattr_index.data_start, pointer)
                (length,) = value_cursor.unpack("<I")
            self.xattr_work += length + 256
            if length > _MAX_XATTR_VALUE_BYTES or self.xattr_work > _MAX_XATTR_WORK_BYTES:
                raise _Unavailable("inspection-xattr-limit")
            value = value_cursor.take(length)
            if namespace >= len(_XATTR_PREFIXES):
                known = False
                continue
            name = _XATTR_PREFIXES[namespace] + suffix
            if len(name.encode("utf-8")) > 255:
                raise InspectionError("invalid SquashFS xattr name length")
            # Palimpsest mounts OverlayFS without userxattr. user.overlay.* is ordinary data.
            if name == "trusted.overlay.opaque":
                if value not in (b"y", b"x"):
                    raise InspectionError("invalid SquashFS overlay opacity value")
                opaque = value.decode("ascii")
            elif name == "trusted.overlay.whiteout":
                xwhiteout = True
            elif name.startswith("trusted.overlay."):
                raise _Unavailable("overlay-control-unsupported")
            else:
                values[name] = base64.b64encode(value).decode("ascii")
        if not known:
            self.note("xattr-namespace-unsupported")
            return None, opaque, xwhiteout
        return (report_digest(values) if values else _EMPTY_XATTRS), opaque, xwhiteout

    def data(self, offset: int, size: int, capacity: int) -> bytes:
        length = size & (_UNCOMPRESSED_DATA - 1)
        if size >> 25 or not 0 < length <= capacity or offset < self.data_start:
            raise InspectionError("invalid SquashFS data block descriptor")
        raw = self.read(offset, length, self.inode_table)
        block = raw if size & _UNCOMPRESSED_DATA else self.expand(raw, capacity)
        self.charge_expanded(len(block))
        return block

    def owner(self, index: int) -> int:
        if index not in self._id_cache:
            (self._id_cache[index],) = self.indexed(self.ids, index, "<I")
        return self._id_cache[index]

    def content(self, cursor: _Cursor, start: int, size: int, fragment: int, offset: int) -> str | None:
        blocks, tail = divmod(size, self.block_size)
        if fragment != _NO_INDEX:
            if (
                self.fragments is None
                or fragment >= self.fragments.count
                or not tail
                or offset + tail > self.block_size
            ):
                raise InspectionError("invalid SquashFS file fragment")
        elif tail:
            blocks += 1
        if self.content_bytes + size > _MAX_CONTENT_BYTES:
            self.note("inspection-content-limit")
            return None
        self.content_bytes += size
        digest = hashlib.sha256()
        for block in range(blocks):
            self.checkpoint()
            (stored,) = cursor.unpack("<I")
            expected = tail if tail and fragment == _NO_INDEX and block == blocks - 1 else self.block_size
            if stored:
                data = self.data(start, stored, expected)
                if len(data) != expected:
                    raise InspectionError("invalid SquashFS file block size")
                start += stored & (_UNCOMPRESSED_DATA - 1)
                digest.update(data)
            else:
                if self._zeroes is None:
                    self._zeroes = bytes(self.block_size)
                digest.update(memoryview(self._zeroes)[:expected])
        if fragment != _NO_INDEX:
            assert self.fragments is not None
            if self._last_fragment is None or self._last_fragment[0] != fragment:
                start, stored, _ = self.indexed(self.fragments, fragment, "<QII")
                self._last_fragment = (fragment, self.data(start, stored, self.block_size))
            payload = self._last_fragment[1]
            if offset + tail > len(payload):
                raise InspectionError("truncated SquashFS file fragment")
            digest.update(memoryview(payload)[offset : offset + tail])
        return "sha256:" + digest.hexdigest()

    def inode(self, reference: int, *, root: bool = False) -> _Inode:
        if reference in self._inode_cache:
            self._inode_cache.move_to_end(reference)
            return self._inode_cache[reference]
        cursor = _Cursor(self, self.inode_table, self.directory_table, reference)
        kind_id, mode, owner, group, _, number = cursor.unpack("<HHHHII")
        if not 0 < number <= self.inodes or mode > 0o7777:
            raise InspectionError("invalid SquashFS inode identity or mode")
        if not 1 <= kind_id <= 14:
            raise InspectionError("invalid SquashFS inode type")
        extended = kind_id > 7
        kind = _KINDS[(kind_id - 1) % 7]
        if root and kind != "dir":
            raise InspectionError("SquashFS root is not a directory")
        if self._inode_refs.setdefault(number, reference) != reference:
            raise InspectionError("conflicting SquashFS inode references")
        uid, gid = self.owner(owner), self.owner(group)
        xattr = _NO_INDEX
        directory = None
        content = None
        size = 0
        link = ""
        if kind == "dir":
            indexes = []
            if extended:
                _, length, start, _, count, offset, xattr = cursor.unpack("<IIIIHHI")
                for _ in range(count):
                    relative, block, name_size = cursor.unpack("<III")
                    if name_size >= 256 or not relative < length - 3:
                        raise InspectionError("invalid SquashFS directory index")
                    self.list_bytes += 256 + 4 * (name_size + 1)
                    if self.list_bytes > _MAX_LIST_BYTES:
                        raise _Unavailable("inspection-directory-index-limit")
                    indexes.append((relative, block, _name(cursor.take(name_size + 1))))
            else:
                start, _, length, offset, _ = cursor.unpack("<IIHHI")
            if length < 3 or offset >= _META_BYTES:
                raise InspectionError("invalid SquashFS directory inode")
            directory = _Directory((start << 16) | offset, length - 3, tuple(indexes))
        elif kind == "file":
            if extended:
                start, size, _, _, fragment, offset, xattr = cursor.unpack("<QQQIIII")
            else:
                start, fragment, offset, size = cursor.unpack("<IIII")
            content = self.content(cursor, start, size, fragment, offset)
        elif kind == "symlink":
            _, length = cursor.unpack("<II")
            if not length:
                raise InspectionError("invalid SquashFS symlink size")
            if length > _MAX_PATH_BYTES:
                raise _Unavailable("inspection-link-limit")
            link = _text(cursor.take(length))
            if extended:
                (xattr,) = cursor.unpack("<I")
        else:
            cursor.take(4)  # nlink
            if kind in ("block", "char"):
                (device,) = cursor.unpack("<I")
                major = (device >> 8) & 0xFFF
                minor = (device & 0xFF) | ((device >> 12) & 0xFFF00)
                link = f"{major}:{minor}"
            if extended:
                (xattr,) = cursor.unpack("<I")
        attrs, opaque, xwhiteout = self.xattrs(xattr)
        if (opaque and kind != "dir") or (xwhiteout and (kind != "file" or size != 0)):
            raise InspectionError("SquashFS overlay control is on an invalid inode")
        inode = _Inode(number, kind, mode, uid, gid, size, link, attrs, opaque, xwhiteout, content, directory)
        if directory is None:
            self._inode_cache[reference] = inode
            if len(self._inode_cache) > 512:
                self._inode_cache.popitem(last=False)
        return inode

    def names(self, directory: _Directory) -> Iterator[tuple[str, int, int, str]]:
        if not directory.size:
            return
        cursor = _Cursor(self, self.directory_table, self.directory_end, directory.reference)
        left = directory.size
        indexes = iter(directory.indexes)
        index = next(indexes, None)
        previous = None
        while left:
            self.checkpoint()
            if left < 12:
                raise InspectionError("truncated SquashFS directory header")
            relative = directory.size - left
            header_block = cursor.following if cursor.offset == len(cursor.block) else cursor.position
            count, block, base = cursor.unpack("<III")
            if count >= 256:
                raise InspectionError("invalid SquashFS directory header")
            left -= 12
            for position in range(count + 1):
                if left < 8:
                    raise InspectionError("truncated SquashFS directory entry")
                offset, delta, kind, length = cursor.unpack("<HhHH")
                if length >= 256 or length + 9 > left or not 1 <= kind <= 7:
                    raise InspectionError("invalid SquashFS directory entry")
                left -= length + 9
                raw = cursor.take(length + 1)
                if previous is not None and raw <= previous:
                    raise InspectionError("unsorted or duplicate SquashFS directory name")
                previous = raw
                name = _name(raw)
                if position == 0 and index is not None and index[0] <= relative:
                    # Indexes designate a header by directory-relative position, block, and first name.
                    if index != (relative, header_block - self.directory_table, name):
                        raise InspectionError("invalid SquashFS directory index target")
                    index = next(indexes, None)
                yield name, (block << 16) | offset, base + delta, _KINDS[kind - 1]
        if index is not None:
            raise InspectionError("unmatched SquashFS directory index")

    def note(self, reason: str) -> None:
        if self.reason is None:
            self.reason = reason

    def root(self) -> tuple[_Inode, tuple[int, int, int, str]]:
        root = self.inode(self.root_ref, root=True)
        assert root.directory is not None
        if root.opaque == "y" or root.xattrs is None:
            raise InspectionError("SquashFS root has opaque or unavailable xattrs")
        for count, (name, _, _, _) in enumerate(self.names(root.directory), 1):
            if name == _OPAQUE_MARKER:
                raise InspectionError("SquashFS root opacity is not representable")
            if count > _MAX_ROOT_NAMES:
                raise _Unavailable("inspection-root-name-limit")
        return root, (root.mode, root.uid, root.gid, root.xattrs)

    def visit(self, parent: _Inode, path: str = "", path_bytes: int = 0, depth: int = 0) -> bool:
        assert parent.directory is not None
        if parent.number in self._directories:
            raise InspectionError("cyclic or multiply linked SquashFS directory")
        self._directories.add(parent.number)
        marker = False
        for name, reference, number, kind in self.names(parent.directory):
            self.checkpoint()
            if len(self.entries) >= _MAX_ENTRIES:
                raise _Unavailable("inspection-entry-limit")
            child_bytes = path_bytes + bool(path) + len(name.encode("utf-8"))
            self.list_bytes += (4 * child_bytes) + 256
            if child_bytes > _MAX_PATH_BYTES or depth >= _MAX_DEPTH or self.list_bytes > _MAX_LIST_BYTES:
                raise _Unavailable("inspection-path-limit")
            node = self.inode(reference)
            if node.number != number or node.kind != kind:
                raise InspectionError("SquashFS directory entry disagrees with inode")
            whiteout = node.kind == "char" and node.link == "0:0"
            if node.xwhiteout:
                if parent.opaque != "x" or name.startswith(".wh."):
                    raise InspectionError("unrepresentable SquashFS overlay whiteout")
                whiteout = True
            if name.startswith(".wh."):
                if not (whiteout or (node.kind == "file" and not node.size)):
                    raise InspectionError("malformed SquashFS whiteout marker")
                if name == _OPAQUE_MARKER:
                    if not path:
                        raise InspectionError("SquashFS root opacity is not representable")
                    marker = True
                    continue
                name = name[4:]
                whiteout = True
            child = f"{path}/{name}" if path else name
            if child in self._paths:
                raise InspectionError("duplicate SquashFS path after whiteout translation")
            self._paths.add(child)
            if whiteout:
                self.entries.append(Entry(child, whiteout=True))
            else:
                entry = Entry(
                    child,
                    kind=node.kind,
                    mode=node.mode,
                    uid=node.uid,
                    gid=node.gid,
                    size=node.size,
                    link=node.link,
                    opaque=node.opaque == "y",
                    xattrs=node.xattrs,
                    content=node.content,
                )
                position = len(self.entries)
                self.entries.append(entry)
                if node.directory is not None and self.visit(node, child, child_bytes, depth + 1):
                    self.entries[position] = replace(entry, opaque=True)
        return marker


def _text(raw: bytes) -> str:
    try:
        result = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        raise InspectionError("SquashFS metadata is not strict UTF-8") from exc
    if "\0" in result:
        raise InspectionError("SquashFS metadata contains NUL")
    return result


def _name(raw: bytes) -> str:
    name = _text(raw)
    if name in ("", ".", "..") or "/" in name:
        raise InspectionError("invalid SquashFS directory name")
    return name


@contextmanager
def _open_reader(path: Path) -> Iterator[_Reader]:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise InspectionError("SquashFS inspection requires a regular file")
            yield _Reader(fd, info.st_size)
        finally:
            os.close(fd)
    except _Unavailable as exc:
        raise InspectionError("SquashFS root admission unavailable") from exc
    except (OSError, MigrationInputError) as exc:
        raise InspectionError("cannot inspect valid SquashFS layer records") from exc


def inspect_root(path: Path) -> tuple[int, int, int, str]:
    """Admit and return only the root; no non-root inode or file blocks are read."""
    with _open_reader(path) as reader:
        _, root = reader.root()
        return root


def inspect_layer(path: Path) -> LayerListing:
    """List the private verified layer; root failures and malformed records are hard errors."""
    with _open_reader(path) as reader:
        node, root = reader.root()
        try:
            reader.visit(node)
        except _Unavailable as exc:
            return LayerListing(tuple(reader.entries), root, False, False, str(exc))
        return LayerListing(tuple(reader.entries), root, True, reader.reason is None, reader.reason)
