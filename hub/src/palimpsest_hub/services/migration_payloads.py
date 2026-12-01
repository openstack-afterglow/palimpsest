"""Read exact authorized publication bytes, not ambient CAS or staged paths."""

import hashlib
import os
import stat
from contextlib import ExitStack, contextmanager
from time import monotonic

from fastapi import HTTPException

from palimpsest_hub.config import get_settings
from palimpsest_hub.services import published_images
from palimpsest_hub.services.ceph_scoped_store import scoped_destination
from palimpsest_hub.services.hub_store import FinalizedBlob, HubStoreError

_LOCAL_BINDING = {"kind": "local", "root": "blobs/sha256"}
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
PayloadStamp = tuple[int, int, int, int, int, int]


@contextmanager
def _publication_directory(store, image):
    with ExitStack() as stack:
        binding = image["storage_binding"]
        destination = None
        if binding == _LOCAL_BINDING:
            root = published_images._open_directory(store.root.resolve())
            stack.callback(os.close, root)
        elif isinstance(binding, dict) and binding.get("kind") == "manila-namespace-v1":
            base, fresh = published_images.storage_destination(store)
            if fresh.get("kind") != "manila":
                raise HubStoreError("missing publication mount")
            stack.callback(base.close)
            settings = get_settings()
            destination = scoped_destination(
                (base, fresh),
                {"user_id": image["created_by"], "project_id": image["project_id"]},
                image["visibility"],
                settings.palimpsest_hub_publication_manila_fs_name,
                settings.palimpsest_hub_publication_manila_data_pool,
                create=False,
            )
            stack.pop_all()
            stack.callback(destination.close)
            if binding != destination.binding:
                raise HubStoreError("publication scope binding changed")
            root = destination.fd
        else:
            raise HubStoreError("unsupported publication storage binding")
        parent = os.open("blobs", _DIRECTORY_FLAGS, dir_fd=root)
        stack.callback(os.close, parent)
        leaf = os.open("sha256", _DIRECTORY_FLAGS, dir_fd=parent)
        stack.callback(os.close, leaf)
        if destination is not None:
            destination.pin_target([root, parent, leaf])
        yield leaf, destination
        if destination is not None:
            destination.check_identity()


@contextmanager
def _checked_directory(store, image):
    try:
        with _publication_directory(store, image) as handles:
            yield handles
    except (OSError, HubStoreError, ValueError, KeyError, TypeError):
        raise HTTPException(409, "Published migration payload unavailable or changed") from None


def _stable(info):
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _verify(leaf, destination, digest, size, snapshot, deadline):
    name = digest[7:]
    with os.fdopen(os.open(name, _FILE_FLAGS, dir_fd=leaf), "rb") as source, ExitStack() as stack:
        opened = os.fstat(source.fileno())
        if not stat.S_ISREG(opened.st_mode) or opened.st_size != size:
            raise HubStoreError("publication payload identity differs")
        if destination is not None:
            destination.check_payload_layout(source.fileno())
        outgoing = stack.enter_context(snapshot.open("xb")) if snapshot is not None else None
        sha = hashlib.sha256()
        md5 = hashlib.md5() if outgoing is not None else None  # noqa: S324 — non-authoritative publication index
        remaining = size
        while remaining:
            if monotonic() >= deadline:
                raise HTTPException(503, "Migration payload verification timed out", headers={"Retry-After": "5"})
            chunk = source.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise HubStoreError("publication payload length changed")
            remaining -= len(chunk)
            sha.update(chunk)
            if outgoing is not None:
                md5.update(chunk)
                outgoing.write(chunk)
        stamp = _stable(opened)
        if (
            source.read(1)
            or "sha256:" + sha.hexdigest() != digest
            or _stable(os.fstat(source.fileno())) != stamp
            or _stable(os.stat(name, dir_fd=leaf, follow_symlinks=False)) != stamp
        ):
            raise HubStoreError("publication payload changed")
        if destination is not None:
            destination.check_payload_layout(source.fileno())
        return (FinalizedBlob(digest, md5.hexdigest(), size) if md5 is not None else None), stamp


def verify_payloads(store, images, *, scratch=None, retain=(), deadline):
    """Verify each digest independently per recorded namespace; snapshot each needed digest once."""
    verified = set()
    saved = {}
    for image in images:
        with _checked_directory(store, image) as (leaf, destination):
            directory = os.fstat(leaf)
            for item in image["manifest"]["layers"]:
                digest, size = item["digest"], item["size_bytes"]
                identity = (directory.st_dev, directory.st_ino, digest, size)
                if identity in verified and (digest not in retain or digest in saved):
                    continue
                snapshot = scratch / digest[7:] if digest in retain and digest not in saved else None
                evidence, _ = _verify(leaf, destination, digest, size, snapshot, deadline)
                if snapshot is not None:
                    saved[digest] = (snapshot, evidence)
                verified.add(identity)
    return saved


def pin_launch_payloads(store, image, *, deadline) -> dict[str, PayloadStamp]:
    """Hash each exact lower once; return its storage stamp for final admission."""
    stamps = {}
    with _checked_directory(store, image) as (leaf, destination):
        for item in image["manifest"]["layers"]:
            digest = item["digest"]
            if digest not in stamps:
                _, stamps[digest] = _verify(leaf, destination, digest, item["size_bytes"], None, deadline)
    return stamps


def recheck_launch_payloads(store, image, stamps: dict[str, PayloadStamp]) -> None:
    """Confirm the hashed lowers still name the same files without reading their content."""
    layers = {item["digest"] for item in image["manifest"]["layers"]}
    if stamps.keys() != layers:
        raise HTTPException(409, "Published migration payload proof is incomplete")
    with _checked_directory(store, image) as (leaf, _):
        for digest, expected in stamps.items():
            if _stable(os.stat(digest[7:], dir_fd=leaf, follow_symlinks=False)) != expected:
                raise HubStoreError("publication payload changed after hashing")
