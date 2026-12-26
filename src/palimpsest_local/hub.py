"""A synchronous, stdlib-only client for the Keystone-authenticated Palimpsest Hub API.

Every request is prefixed with :data:`HUB_API_PREFIX` and carries exactly one
credential form: ``X-Auth-Token: <token>`` (and optional ``X-Project-Id``) for a
Keystone token, ``Authorization: Bearer ppi_v1_...`` for an image API key, or no
credential header at all for anonymous public image reads. Downloads (:meth:`HubClient.pull_blob`) verify SHA-256
after every transfer and resume interrupted transfers from a ``<destination>.part`` file
plus an owner-only JSON sidecar. Uploads (:meth:`HubClient.push_blob`) honor the Hub's
``completed``/``registered`` existing-blob short-circuit and persist enough state to
resume an interrupted upload across process restarts against a Hub that exposes the
additive offset-query route; against an older Hub (``GET /uploads/{id}`` answering 404/405)
the client falls back to starting a fresh session rather than trusting an unverifiable local offset.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import stat
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .digest import digest_file, normalize_digest
from .errors import DigestMismatchError, HubError
from .hub_volume_selectors import VolumeSelectorError, check_selector_limits, normalize_selectors
from .state import delete_transfer, fingerprint, read_transfer, write_transfer

HUB_API_PREFIX = "/v1"
DEFAULT_HUB_URL = "https://palimpsest.dmslab.re.kr"

MEDIA_TYPE_LAYER_SQUASHFS = "application/vnd.afterglow.palimpsest.layer.squashfs.v1"
MEDIA_TYPE_LAYER_CONFIG = "application/vnd.afterglow.palimpsest.layer.config.v1+json"
MEDIA_TYPE_BUILDKIT_CACHE = "application/vnd.afterglow.palimpsest.buildkit.cache.v1.tar"
MEDIA_TYPE_IMAGE_QCOW2 = "application/vnd.afterglow.palimpsest.image.qcow2.v1"
MEDIA_TYPE_IMAGE_RAW = "application/vnd.afterglow.palimpsest.image.raw.v1"

KIND_BUILDKIT_CACHE = "buildkit-cache"
KIND_CLOUD_IMAGE = "cloud-image"

DISK_FORMAT_MEDIA_TYPES: dict[str, str] = {
    "qcow2": MEDIA_TYPE_IMAGE_QCOW2,
    "raw": MEDIA_TYPE_IMAGE_RAW,
}

_DOWNLOAD_CHUNK = 1024 * 1024
_UPLOAD_CHUNK = 8 * 1024 * 1024
_MAX_UPLOAD_CONFLICT_RETRIES = 3
_CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
IMAGE_KEY_RE = re.compile(r"ppi_v1_[0-9a-f]{32}\.[A-Za-z0-9_-]{43}", re.ASCII)
HUB_CREDENTIAL_KINDS = ("keystone", "image-key", "anonymous")


def _expected_media_type(metadata: dict[str, Any]) -> str:
    explicit = metadata.get("media_type")
    if isinstance(explicit, str):
        return explicit
    if metadata.get("kind") == KIND_CLOUD_IMAGE:
        disk_format = metadata.get("disk_format")
        if disk_format not in DISK_FORMAT_MEDIA_TYPES:
            raise HubError("cloud-image upload metadata requires a supported disk_format")
        return DISK_FORMAT_MEDIA_TYPES[disk_format]
    return MEDIA_TYPE_LAYER_SQUASHFS


def _verify_existing_registration(digest: str, metadata: dict[str, Any], registration: dict[str, Any]) -> None:
    """Refuse a zero-byte upload shortcut that would silently discard its descriptor."""
    expected: dict[str, Any] = {
        "blob_digest": digest,
        "name": metadata.get("name"),
        "kind": metadata.get("kind", "squashfs"),
        "media_type": _expected_media_type(metadata),
    }
    for field in (
        "disk_format",
        "arch",
        "os_variant",
        "chain_id",
        "parent_digest",
        "base_image_digest",
        "ubuntu_base",
        "python_version",
    ):
        if field in metadata:
            expected[field] = metadata[field]
    conflicts = sorted(field for field, value in expected.items() if registration.get(field) != value)
    if metadata.get("is_published") is True and registration.get("is_published") is not True:
        conflicts.append("is_published")
    if conflicts:
        raise HubError(
            f"blob {digest} is already registered with incompatible descriptor fields: " + ", ".join(conflicts)
        )


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_json(path: Path) -> dict[str, Any] | None:
    """Best-effort read of a small local JSON sidecar; ``None`` when absent or corrupt."""
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    """Write ``data`` to ``path`` as owner-only (0600) bytes via ``fsync`` + rename."""
    directory = path.parent
    with contextlib.suppress(OSError):
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(directory), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(json.dumps(data).encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


class LocalPayloadIntegrityError(HubError):
    """A local payload failed re-verification before or during staging; not a Hub outcome."""


# How a Hub instance runs its layer stack. The first is the default; the Hub decides availability.
INSTANCE_RUNTIME_MODES = ("oci-chroot", "oci-root")


class HubClient:
    """Talks to a single Palimpsest Hub instance over ``urllib`` — no third-party deps."""

    def __init__(
        self,
        base_url: str,
        token: str | None,
        *,
        project_id: str | None = None,
        timeout_seconds: float = 300.0,
        credential: str = "keystone",
    ) -> None:
        normalized_base = (base_url or "").strip().rstrip("/")
        if not normalized_base:
            raise HubError("hub base_url must be nonempty")
        if credential not in HUB_CREDENTIAL_KINDS:
            raise HubError("unsupported hub credential kind")
        if credential == "anonymous":
            if token is not None or project_id:
                raise HubError("anonymous hub access must not carry a token or project")
        elif not token or not token.strip():
            raise HubError("hub token must be nonempty")
        elif credential == "image-key":
            # Never echo a malformed value: it may still be a real secret.
            if IMAGE_KEY_RE.fullmatch(token.strip()) is None:
                raise HubError("image API key must be a complete ppi_v1_ key")
            if project_id:
                raise HubError("image API keys are bound to their issuing project; do not select a project")
        if timeout_seconds <= 0:
            raise HubError("timeout_seconds must be positive")
        self._base_url = normalized_base
        self._credential = credential
        self._token = token.strip() if token else ""
        self._project_id = project_id.strip() if project_id and project_id.strip() else None
        self._timeout_seconds = timeout_seconds
        self._opener = urllib.request.build_opener(_NoRedirectHandler)

    def __repr__(self) -> str:
        return f"HubClient(base_url={self._base_url!r}, timeout_seconds={self._timeout_seconds!r})"

    @property
    def public_credential_id(self) -> str | None:
        """The non-secret ``ppi_v1_<32 hex>`` id of an image key; ``None`` for other credentials."""
        return self._token.split(".", 1)[0] if self._credential == "image-key" else None

    # -- low-level transport --------------------------------------------------

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "***REDACTED***") if self._token else text

    def _open(
        self,
        method: str,
        path: str,
        *,
        query: dict[str, Any] | None = None,
        body: Any = None,
        content_type: str | None = None,
        headers: dict[str, str] | None = None,
        before_send: Callable[[], None] | None = None,
    ):
        prefix = HUB_API_PREFIX.rstrip("/")
        if not path.startswith(prefix):
            full_path = f"{prefix}{path}"
        else:
            full_path = path
        url = f"{self._base_url}{full_path}"
        if query:
            filtered = {key: value for key, value in query.items() if value is not None}
            if filtered:
                url = f"{url}?{urllib.parse.urlencode(filtered)}"
        request_headers = {}
        if self._credential == "keystone":
            request_headers["X-Auth-Token"] = self._token
            if self._project_id:
                request_headers["X-Project-Id"] = self._project_id
        elif self._credential == "image-key":
            request_headers["Authorization"] = "Bearer " + self._token
        if content_type is not None:
            request_headers["Content-Type"] = content_type
        if headers:
            request_headers.update(headers)
        request = urllib.request.Request(url, data=body, method=method, headers=request_headers)
        if before_send is not None:
            before_send()
        try:
            return self._opener.open(request, timeout=self._timeout_seconds)  # noqa: S310 - operator-controlled URL
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError as exc:
            error = HubError(self._redact(f"cannot reach hub at {self._base_url}: {exc.reason}"))
            error.transport_timeout = isinstance(exc.reason, TimeoutError)
            raise error from exc

    def _wrap_http_error(self, exc: urllib.error.HTTPError, method: str, path: str) -> HubError:
        try:
            detail = exc.read(16 * 1024).decode("utf-8", errors="replace")
        except OSError:
            detail = ""
        try:
            parsed = json.loads(detail)
        except (ValueError, RecursionError):
            parsed = None
        structured = parsed.get("detail") if isinstance(parsed, dict) else None
        message = detail[:300]
        if isinstance(structured, dict) and str(structured.get("code", "")).startswith("devcontainer_"):
            message = json.dumps(structured, ensure_ascii=True)
        error = HubError(self._redact(f"{method} {path} failed (HTTP {exc.code}): {message}"))
        error.http_status = exc.code
        error.detail = structured
        retry_after = exc.headers.get("Retry-After") if exc.headers is not None else None
        error.retry_after = int(retry_after) if isinstance(retry_after, str) and retry_after.isdigit() else None
        return error

    def _json_request(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        query: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> Any:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        try:
            with self._open(
                method,
                path,
                query=query,
                body=body,
                headers=headers,
                content_type="application/json" if body is not None else None,
                before_send=before_send,
            ) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise self._wrap_http_error(exc, method, path) from exc
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise HubError(f"malformed JSON response from hub for {method} {path}") from exc

    def push_image(
        self,
        manifest: dict,
        blobs: dict[str, Path],
        *,
        name: str,
        request_id: str,
        visibility: str = "private",
        source_closure: list[dict] | None = None,
        source_blobs: dict[str, Path] | None = None,
    ) -> dict:
        """Transfer supplied new payloads, then ALWAYS register the full logical image.

        Existing physical bytes never short-circuit graph/image registration.
        Uploads use user-and-project staging, not legacy mutable layer descriptors.
        An optional OCI source closure is staged through the same route and
        declared in the registration request.
        """
        from .image_manifest import normalize_manifest

        if visibility not in ("private", "internal", "public"):
            raise HubError("invalid image visibility")
        full = normalize_manifest(manifest)
        unique = {item["digest"]: item for item in full["layers"]}
        source_unique: dict[str, dict] = {}
        for item in source_closure or ():
            if source_unique.setdefault(item["digest"], item)["size_bytes"] != item["size_bytes"]:
                raise HubError("source closure declares one digest with two sizes")
        if source_blobs and source_closure is None:
            raise HubError("source blobs require a declared source closure")
        self._stage_image_payloads(unique, blobs)
        self._stage_image_payloads(source_unique, source_blobs or {})
        return self.publish_image(
            full, name=name, request_id=request_id, visibility=visibility, source_closure=source_closure
        )

    def _stage_image_payloads(self, unique: dict, blobs: dict[str, Path]) -> None:
        if set(blobs) - set(unique):
            raise HubError("image blob mapping contains payloads absent from manifest")
        for digest, source in blobs.items():
            item, path = unique[digest], Path(source)
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            try:
                fd = os.open(path, flags)
            except OSError:
                raise LocalPayloadIntegrityError(f"local payload {digest} is no longer readable") from None
            with os.fdopen(fd, "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_size != item["size_bytes"]:
                    raise LocalPayloadIntegrityError(f"local payload {digest} size/type differs from its manifest")
                import hashlib

                sha = hashlib.sha256()
                while chunk := stream.read(_DOWNLOAD_CHUNK):
                    sha.update(chunk)
                if "sha256:" + sha.hexdigest() != digest:
                    raise LocalPayloadIntegrityError(f"local payload {digest} digest differs from its manifest")
                stream.seek(0)
                route = f"/published-images/blobs/{digest}"
                try:
                    with self._open(
                        "PUT",
                        route,
                        body=stream,
                        content_type="application/octet-stream",
                        headers={"Content-Length": str(before.st_size), "X-Content-SHA256": digest},
                    ) as response:
                        response.read()
                except urllib.error.HTTPError as exc:
                    raise self._wrap_http_error(exc, "PUT", route) from exc
                after = os.fstat(stream.fileno())
                if any(
                    getattr(before, field) != getattr(after, field)
                    for field in ("st_dev", "st_ino", "st_size", "st_mtime_ns", "st_ctime_ns")
                ):
                    raise LocalPayloadIntegrityError(f"local payload {digest} changed during upload")

    def publish_image(
        self,
        manifest: dict,
        *,
        name: str,
        request_id: str,
        visibility: str = "private",
        source_closure: list[dict] | None = None,
    ) -> dict:
        """Register exact user-staged or authorized reusable payload references."""
        from .image_manifest import normalize_manifest

        if visibility not in ("private", "internal", "public"):
            raise HubError("invalid image visibility")
        payload = {
            "manifest": normalize_manifest(manifest),
            "name": name,
            "request_id": request_id,
            "visibility": visibility,
        }
        if source_closure is not None:
            payload["source_closure"] = source_closure
        return self._json_request("POST", "/published-images", payload)

    def push_image_extension(
        self,
        base_image_id: str,
        layers: list[dict],
        blobs: dict[str, Path],
        *,
        name: str,
        request_id: str,
        visibility: str = "private",
        metadata: dict | None = None,
    ) -> dict:
        """Extend the Hub's full base without exposing its private runtime values."""
        if visibility not in ("private", "internal", "public"):
            raise HubError("invalid image visibility")
        if not isinstance(layers, list) or not 1 <= len(layers) <= 128:
            raise HubError("extension requires one to 128 new layers")
        clean, unique = [], {}
        for layer in layers:
            if not isinstance(layer, dict) or set(layer) - {"digest", "size_bytes", "source", "id", "parent_id"}:
                raise HubError("invalid extension layer fields")
            digest = normalize_digest(layer.get("digest", ""))
            size = layer.get("size_bytes")
            if digest is None or type(size) is not int or size < 1:
                raise HubError("invalid extension payload descriptor")
            if digest in unique and unique[digest]["size_bytes"] != size:
                raise HubError("extension payload sizes conflict")
            item = {"digest": digest, "size_bytes": size}
            if "source" in layer:
                item["source"] = layer["source"]
            clean.append(item)
            unique[digest] = item
        self._stage_image_payloads(unique, blobs)
        return self._json_request(
            "POST",
            "/published-images/extensions",
            {
                "base_image_id": base_image_id,
                "layers": clean,
                "name": name,
                "request_id": request_id,
                "visibility": visibility,
                "metadata": metadata,
            },
        )

    def image_quota_usage(self, *, subject_kind: str | None = None, subject_id: str | None = None) -> dict:
        """Read own effective limits, or a subject's usage with human system admin authority."""
        if subject_kind is None and subject_id is None:
            return self._json_request("GET", "/published-images/quota")
        if subject_kind not in ("user", "project") or not subject_id:
            raise HubError("quota usage requires both subject_kind (user|project) and subject_id")
        return self._json_request(
            "GET", "/admin/image-quota/usage", query={"subject_kind": subject_kind, "subject_id": subject_id}
        )

    @staticmethod
    def _quota_override_path(subject_kind: str, subject_id: str, visibility: str) -> str:
        if (
            subject_kind not in ("user", "project")
            or visibility not in ("private", "internal", "public")
            or (subject_kind == "project") != (visibility == "internal")
            or not isinstance(subject_id, str)
            or not subject_id
        ):
            raise HubError("quota override requires a user private/public scope or a project internal scope")
        return "/admin/image-quota/overrides/" + "/".join(
            urllib.parse.quote(item, safe="") for item in (subject_kind, subject_id, visibility)
        )

    def set_image_quota_override(
        self,
        subject_kind: str,
        subject_id: str,
        visibility: str,
        *,
        max_images: int | None,
        max_chain_bytes: int | None,
        max_source_bytes: int | None,
    ) -> dict:
        """Replace all three subject limits; None means unlimited, never inherit."""
        path = self._quota_override_path(subject_kind, subject_id, visibility)
        limits = dict(max_images=max_images, max_chain_bytes=max_chain_bytes, max_source_bytes=max_source_bytes)
        if any(
            value is not None and (type(value) is not int or not 0 <= value <= 2**63 - 1) for value in limits.values()
        ):
            raise HubError("quota limits must be null or integers between 0 and 2**63 - 1")
        return self._json_request("PUT", path, limits)

    def remove_image_quota_override(self, subject_kind: str, subject_id: str, visibility: str) -> dict:
        """Restore tier inheritance without deleting publications; retain the audit history."""
        return self._json_request("DELETE", self._quota_override_path(subject_kind, subject_id, visibility))

    def image_quota_override_history(
        self,
        subject_kind: str,
        subject_id: str,
        visibility: str,
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> dict:
        return self._json_request(
            "GET",
            self._quota_override_path(subject_kind, subject_id, visibility) + "/history",
            query={"limit": limit, "offset": offset},
        )

    def list_published_images(self, *, limit: int = 100, offset: int = 0) -> dict:
        return self._json_request("GET", "/published-images", query={"limit": limit, "offset": offset})

    def get_published_image(self, image_id: str) -> dict:
        return self._json_request("GET", "/published-images/" + urllib.parse.quote(image_id, safe=""))

    def check_layer_composition(self, request: dict[str, Any]) -> dict[str, Any]:
        """Check exact publication and payload pins in caller order without publishing."""
        return self._json_request("POST", "/layer-compositions/check", request)

    def create_layer_composition(self, request: dict[str, Any]) -> dict[str, Any]:
        """Publish from exact reviewed pins without inferring acknowledgement or retrying."""
        return self._json_request("POST", "/layer-compositions", request)

    def check_base_migration(self, request: dict[str, Any]) -> dict[str, Any]:
        """Check exact published inputs and store the structure report without registering an image."""
        return self._json_request("POST", "/base-migrations/check", request)

    def get_base_migration_report(self, report_id: str) -> dict[str, Any]:
        return self._json_request("GET", "/base-migrations/" + urllib.parse.quote(report_id, safe=""))

    def register_base_migration(self, report_id: str, request: dict[str, Any]) -> dict[str, Any]:
        """Register from a reviewed report without choosing or retrying any acknowledgement."""
        return self._json_request(
            "POST", "/base-migrations/" + urllib.parse.quote(report_id, safe="") + "/register", request
        )

    def open_published_image_blob(self, image_id: str, digest: str):
        """Open one payload stream authorized by its exact image; caller verifies bytes."""
        if not isinstance(digest, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None:
            raise HubError("published payload identity must be a canonical SHA-256 digest")
        route = "/published-images/" + urllib.parse.quote(image_id, safe="") + "/blobs/" + digest
        try:
            return self._open("GET", route)
        except urllib.error.HTTPError as exc:
            raise self._wrap_http_error(exc, "GET", route) from exc

    def get_layer_node(self, node_id: str, *, project_id: str | None = None, image_id: str | None = None) -> dict:
        return self._json_request(
            "GET",
            "/layer-nodes/" + urllib.parse.quote(node_id, safe=""),
            query={"project_id": project_id, "image_id": image_id},
        )

    def get_layer_children(
        self,
        node_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        project_id: str | None = None,
        image_id: str | None = None,
    ) -> dict:
        return self._json_request(
            "GET",
            "/layer-nodes/" + urllib.parse.quote(node_id, safe="") + "/children",
            query={"limit": limit, "offset": offset, "project_id": project_id, "image_id": image_id},
        )

    def get_layer_ancestors(self, node_id: str, *, project_id: str | None = None, image_id: str | None = None) -> dict:
        return self._json_request(
            "GET",
            "/layer-nodes/" + urllib.parse.quote(node_id, safe="") + "/ancestors",
            query={"project_id": project_id, "image_id": image_id},
        )

    def create_native_instance(self, request: dict[str, Any]) -> dict[str, Any]:
        """Run a finite native workload through an explicitly approved server profile."""
        return self._json_request("POST", "/native-instances", request)

    def resume_native_instance(self, instance_id: str, request: dict[str, Any]) -> dict[str, Any]:
        """Resume only through the operator-native API, carrying the exact request and risk acknowledgement."""
        return self._json_request(
            "POST", "/native-instances/" + urllib.parse.quote(instance_id, safe="") + "/resume", request
        )

    def list_native_instances(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._json_request("GET", "/native-instances", query={"limit": limit})

    def get_native_instance(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("GET", "/native-instances/" + urllib.parse.quote(instance_id, safe=""))

    def delete_native_instance(self, instance_id: str) -> dict[str, Any]:
        """Delete the exact server-bound native run under its original cleanup authority."""
        return self._json_request("DELETE", "/native-instances/" + urllib.parse.quote(instance_id, safe=""))

    def update_layer(self, digest: str, changes: dict[str, Any], *, config_digest: str) -> dict[str, Any]:
        """Conditionally update descriptor metadata, never overwrite digest-addressed bytes."""
        normalized = normalize_digest(digest)
        expected = normalize_digest(config_digest)
        if normalized is None or expected is None:
            raise HubError("layer and config identities must be SHA-256 digests")
        return self._json_request("PATCH", f"/layers/{normalized}", changes, headers={"If-Match": f'"{expected}"'})

    def upload_build_context(
        self, source: Path, *, max_bytes: int = 16 * 1024 * 1024, before_send=None
    ) -> dict[str, Any]:
        """Stream one descriptor-bound tar; larger operator grants are explicit."""
        import hashlib

        if type(max_bytes) is not int or not 1 <= max_bytes <= 1024**3:
            raise HubError("build context maximum must be 1..1073741824 bytes")
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            original = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(original.st_mode)
                or original.st_uid != os.geteuid()
                or original.st_nlink != 1
                or original.st_mode & 0o022
            ):
                raise HubError("build context must be a single-link owned regular file without external writers")
            if not 1 <= original.st_size <= max_bytes:
                raise HubError(f"build context must contain 1..{max_bytes} bytes")

            def unchanged():
                current = os.fstat(stream.fileno())
                if any(
                    getattr(current, field) != getattr(original, field)
                    for field in (
                        "st_dev",
                        "st_ino",
                        "st_size",
                        "st_mtime_ns",
                        "st_ctime_ns",
                        "st_nlink",
                        "st_uid",
                        "st_mode",
                    )
                ):
                    raise HubError("build context changed during its original upload; never replay")

            digest = hashlib.sha256()
            remaining = original.st_size
            while remaining:
                unchanged()
                chunk = stream.read(min(remaining, 1024**2))
                if not chunk:
                    raise HubError("build context truncated before upload")
                digest.update(chunk)
                remaining -= len(chunk)
            unchanged()
            expected = digest.hexdigest()
            stream.seek(0)

            class Payload:
                def __init__(self):
                    self.remaining = original.st_size
                    self.digest = hashlib.sha256()

                def read(self, size=1024**2):
                    unchanged()
                    if self.remaining == 0:
                        if self.digest.hexdigest() != expected:
                            raise HubError("build context bytes changed during upload; never replay")
                        return b""
                    chunk = stream.read(min(self.remaining, 1024**2, size if size > 0 else 1024**2))
                    if not chunk:
                        raise HubError("build context truncated during upload; never replay")
                    self.remaining -= len(chunk)
                    self.digest.update(chunk)
                    return chunk

            payload = Payload()
            try:
                if before_send is not None:
                    before_send()
                with self._open(
                    "POST",
                    "/build-contexts",
                    body=payload,
                    content_type="application/x-tar",
                    headers={"X-Content-SHA256": "sha256:" + expected, "Content-Length": str(original.st_size)},
                ) as response:
                    unchanged()
                    if payload.remaining or payload.digest.hexdigest() != expected:
                        raise HubError("build context transport did not consume the exact original bytes; never replay")
                    raw = response.read(1024**2 + 1)
                    if len(raw) > 1024**2:
                        raise HubError("build context response exceeds bounded JSON size")
                    receipt = json.loads(raw)
                    if (
                        not isinstance(receipt, dict)
                        or receipt.get("digest") != "sha256:" + expected
                        or receipt.get("size_bytes") != original.st_size
                    ):
                        raise HubError("build context receipt differs from original upload; never replay")
                    return receipt
            except urllib.error.HTTPError as exc:
                raise self._wrap_http_error(exc, "POST", "/build-contexts") from exc

    def import_registry_image(self, request: dict[str, Any]) -> dict[str, Any]:
        """Submit one request_id-bound server import; never execute or retry it locally."""
        return self._json_request("POST", "/registry-imports", request)

    def build_dockerfile(self, request: dict[str, Any]) -> dict[str, Any]:
        """Submit Dockerfile text and an optional previously uploaded context digest."""
        return self._json_request("POST", "/dockerfile-builds", request)

    def build_git(self, request: dict[str, Any]) -> dict[str, Any]:
        """Build a pinned Git Dockerfile or explicitly import a devcontainer config on the Hub."""
        return self._json_request("POST", "/git-builds", request)

    def github_device_authorization(self, request_id: str | None = None) -> dict[str, Any]:
        path = "/git-credentials/device"
        if request_id is not None:
            path += "/" + urllib.parse.quote(request_id, safe="") + "/poll"
        return self._json_request("POST", path)

    def forget_github_credential(self) -> None:
        self._json_request("DELETE", "/git-credentials")

    def link_github_repository(self, repo_url: str) -> dict[str, Any]:
        return self._json_request("POST", "/git-repositories", {"repo_url": repo_url})

    def resolve_github_repository(self, repo_url: str) -> dict[str, Any]:
        return self._json_request("POST", "/git-repositories/resolve", {"repo_url": repo_url})

    def unlink_github_repository(self, link_id: str) -> None:
        self._json_request("DELETE", "/git-repositories/" + urllib.parse.quote(link_id, safe=""))

    def list_image_jobs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._json_request("GET", "/image-jobs", query={"limit": limit})

    def get_image_job(self, job_id: str) -> dict[str, Any]:
        return self._json_request("GET", "/image-jobs/" + urllib.parse.quote(job_id, safe=""))

    def delete_image_job(self, job_id: str) -> None:
        """Delete the caller's finished image job and its published image; payload bytes stay."""
        self._json_request("DELETE", "/image-jobs/" + urllib.parse.quote(job_id, safe=""))

    def delete_published_image(self, image_id: str) -> None:
        """Delete an image the caller published directly; an image of a job goes with `delete_image_job`."""
        self._json_request("DELETE", "/published-images/" + urllib.parse.quote(image_id, safe=""))

    def create_instance(
        self,
        request: dict[str, Any],
        *,
        restart: str | None = None,
        volumes: dict[str, Any] | None = None,
        runtime_mode: str | None = None,
        before_send: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Create through the Hub API with optional exact aliases (these volumes have no backup).

        `runtime_mode` is opt-in: `oci-chroot` is the Hub's default and what an absent value means;
        `oci-root` asks for a VM whose `/` is the composed image and needs an operator-qualified
        carrier `image_id`. Nothing is sent unless it is given.
        """
        if restart is not None:
            request = {**request, "restart": restart}
        if runtime_mode is not None:
            if runtime_mode not in INSTANCE_RUNTIME_MODES:
                raise HubError("runtime_mode must be one of: " + ", ".join(INSTANCE_RUNTIME_MODES))
            if request.get("runtime_mode", runtime_mode) != runtime_mode:
                raise HubError("Specify runtime_mode only once")
            request = {**request, "runtime_mode": runtime_mode}
        if volumes is not None and "volumes" in request:
            raise VolumeSelectorError("Specify volumes only once")
        if volumes is not None or "volumes" in request:
            selectors = normalize_selectors(volumes if volumes is not None else request["volumes"])
            check_selector_limits(selectors)
            if not request.get("image_job_id") or request.get("lifecycle") != "dev":
                raise VolumeSelectorError("volumes requires image_job_id and lifecycle=dev")
            request = {**request, "volumes": selectors}
        return self._json_request("POST", "/instances", request, before_send=before_send)

    def list_instances(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self._json_request("GET", "/instances", query={"limit": limit})

    def get_instance(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("GET", "/instances/" + urllib.parse.quote(instance_id, safe=""))

    def advance_instance(
        self, instance_id: str, *, operation: str, request_id: str, boot_volume_id: str
    ) -> dict[str, Any]:
        """Submit one explicit bound provider effect; never transparently retry it."""
        return self._json_request(
            "POST",
            "/instances/" + urllib.parse.quote(instance_id, safe="") + "/advance",
            {"operation": operation, "request_id": request_id, "boot_volume_id": boot_volume_id},
        )

    def stop_instance(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("POST", "/instances/" + urllib.parse.quote(instance_id, safe="") + "/stop")

    def resume_instance(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("POST", "/instances/" + urllib.parse.quote(instance_id, safe="") + "/resume")

    def renew_instance_lifecycle(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("POST", "/instances/" + urllib.parse.quote(instance_id, safe="") + "/lifecycle/renew")

    def instance_connection(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("GET", "/instances/" + urllib.parse.quote(instance_id, safe="") + "/connection")

    def delete_instance(self, instance_id: str) -> dict[str, Any]:
        return self._json_request("DELETE", "/instances/" + urllib.parse.quote(instance_id, safe=""))

    # -- search / read ----------------------------------------------------------

    def list_images(
        self,
        *,
        ubuntu_base: str | None = None,
        arch: str | None = None,
        os_variant: str | None = None,
        disk_format: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise HubError("limit must be between 1 and 200")
        if type(offset) is not int or offset < 0:
            raise HubError("offset must be a nonnegative integer")
        query = {
            "ubuntu_base": ubuntu_base,
            "arch": arch,
            "os_variant": os_variant,
            "disk_format": disk_format,
            "limit": limit,
            "offset": offset or None,
        }
        return self._json_request("GET", "/images", query=query)

    def list_layers(
        self,
        *,
        name: str | None = None,
        digest: str | None = None,
        digest_prefix: str | None = None,
        offset: int = 0,
        kind: str | None = None,
        chain_id: str | None = None,
        parent_digest: str | None = None,
        arch: str | None = None,
        disk_format: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        if not 1 <= limit <= 200:
            raise HubError("limit must be between 1 and 200")
        if type(offset) is not int or offset < 0:
            raise HubError("offset must be a nonnegative integer")
        if arch is not None and arch not in {"x86_64", "aarch64"}:
            raise HubError("unsupported cloud-image architecture filter")
        if disk_format is not None and disk_format not in DISK_FORMAT_MEDIA_TYPES:
            raise HubError("unsupported cloud-image disk format filter")
        if digest_prefix is not None and (
            not isinstance(digest_prefix, str) or re.fullmatch(r"(?:sha256:)?[0-9a-fA-F]{4,64}", digest_prefix) is None
        ):
            raise HubError("digest_prefix must contain 4–64 hexadecimal characters")
        normalized_chain = normalize_digest(chain_id) if chain_id is not None else None
        normalized_parent = normalize_digest(parent_digest) if parent_digest is not None else None
        query = {
            "name": name,
            "digest": normalize_digest(digest) if digest is not None else None,
            "digest_prefix": digest_prefix,
            "offset": offset or None,
            "kind": kind,
            "chain_id": normalized_chain,
            "parent_digest": normalized_parent,
            "arch": arch,
            "disk_format": disk_format,
            "limit": limit,
        }
        return self._json_request("GET", "/layers", query=query)

    def get_layer(self, digest: str) -> dict[str, Any]:
        normalized = normalize_digest(digest)
        return self._json_request("GET", f"/layers/{normalized}")

    def get_ancestors(self, digest: str) -> list[dict[str, Any]]:
        normalized = normalize_digest(digest)
        return self._json_request("GET", f"/layers/{normalized}/ancestors")

    # -- download -----------------------------------------------------------------

    def pull_blob(self, digest: str, destination: str | Path, *, resume: bool = True) -> Path:
        """Download and verify a blob into ``destination``, resuming a prior partial transfer.

        Streams into ``<destination>.part`` plus an owner-only ``.part.json`` sidecar
        recording the requested digest. A prior partial is resumed with
        ``Range: bytes=<part-size>-`` only when the sidecar's digest matches; an
        unexpected/malformed ``Content-Range`` or a final digest mismatch deletes both
        files and raises. Success atomically renames the verified file into place.
        """
        normalized = normalize_digest(digest)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        part_path = destination.parent / f"{destination.name}.part"
        sidecar_path = destination.parent / f"{destination.name}.part.json"

        offset = 0
        if resume and part_path.is_file() and sidecar_path.is_file():
            record = _read_json(sidecar_path)
            if record is not None and record.get("digest") == normalized:
                offset = part_path.stat().st_size
        if offset == 0:
            part_path.unlink(missing_ok=True)
            sidecar_path.unlink(missing_ok=True)

        _atomic_write_json(sidecar_path, {"digest": normalized})

        headers = {"Range": f"bytes={offset}-"} if offset > 0 else {}
        try:
            with self._open("GET", f"/layers/{normalized}/blob", headers=headers) as resp:
                if offset > 0 and resp.status == 206:
                    content_range = resp.headers.get("Content-Range", "")
                    match = _CONTENT_RANGE_RE.match(content_range)
                    if match is None:
                        raise HubError(f"unexpected Content-Range for resumed download: {content_range!r}")
                    start_byte, end_byte, total_bytes = (int(match.group(i)) for i in (1, 2, 3))
                    if start_byte != offset or end_byte < start_byte or total_bytes <= end_byte:
                        raise HubError(f"invalid Content-Range boundaries: {content_range!r}")
                    with part_path.open("ab") as handle:
                        shutil.copyfileobj(resp, handle, _DOWNLOAD_CHUNK)
                elif resp.status == 200:
                    with part_path.open("wb") as handle:
                        shutil.copyfileobj(resp, handle, _DOWNLOAD_CHUNK)
                else:
                    raise HubError(f"unexpected status {resp.status} for blob download")
        except urllib.error.HTTPError as exc:
            part_path.unlink(missing_ok=True)
            sidecar_path.unlink(missing_ok=True)
            raise self._wrap_http_error(exc, "GET", f"/layers/{normalized}/blob") from exc
        except HubError:
            part_path.unlink(missing_ok=True)
            sidecar_path.unlink(missing_ok=True)
            raise

        actual = digest_file(part_path)
        if actual != normalized:
            part_path.unlink(missing_ok=True)
            sidecar_path.unlink(missing_ok=True)
            raise DigestMismatchError(f"downloaded blob digest mismatch: expected {normalized}, got {actual}")

        os.replace(part_path, destination)
        sidecar_path.unlink(missing_ok=True)
        return destination

    def pull_bundle(self, leaf_digest: str, destination: str | Path, *, include_base_image: bool = False) -> Path:
        """Stream ``POST /bundles`` for a single leaf into ``destination`` (a tar path).

        Bytes are written to ``<destination>.part`` and atomically renamed on success;
        content verification/expansion into an OCI layout is the caller's (oci_layout)
        responsibility, not this transport call's.
        """
        normalized = normalize_digest(leaf_digest)
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        part_path = destination.parent / f"{destination.name}.part"
        payload = {"refs": [normalized], "include_base_image": bool(include_base_image)}
        body = json.dumps(payload).encode("utf-8")
        try:
            with self._open("POST", "/bundles", body=body, content_type="application/json") as resp:
                with part_path.open("wb") as handle:
                    shutil.copyfileobj(resp, handle, _DOWNLOAD_CHUNK)
        except urllib.error.HTTPError as exc:
            part_path.unlink(missing_ok=True)
            raise self._wrap_http_error(exc, "POST", "/bundles") from exc
        os.replace(part_path, destination)
        return destination

    # -- upload -----------------------------------------------------------------------

    def _probe_upload_offset(self, session_id: str, digest: str) -> int | None:
        """Return the hub's authoritative received-byte offset for ``session_id``.

        Returns ``None`` when the hub predates the additive ``GET /uploads/{id}`` route
        (404/405) or the session/digest no longer matches — either way the caller must
        restart a fresh session rather than trust an unverifiable local offset.
        """
        try:
            with self._open("GET", f"/uploads/{session_id}") as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 405):
                return None
            raise self._wrap_http_error(exc, "GET", f"/uploads/{session_id}") from exc
        try:
            payload = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise HubError("malformed upload session response from hub") from exc
        if payload.get("declared_digest") != digest:
            return None
        received = payload.get("received_bytes")
        if not isinstance(received, int) or received < 0:
            raise HubError("malformed upload session response from hub: received_bytes")
        return received

    def push_blob(self, path: str | Path, metadata: dict[str, Any], *, resume: bool = True) -> dict[str, Any]:
        """Upload ``path`` (declaring ``digest`` first) and finalize it with ``metadata``.

        An already-registered blob short-circuits without PATCH/PUT; an existing-but-
        unregistered blob is a typed error (no upload session exists to attach metadata
        to). When ``resume`` is True, an interrupted upload persists state and a later
        call reconciles via :meth:`_probe_upload_offset` before resuming.
        """
        if metadata.get("kind") == KIND_BUILDKIT_CACHE or metadata.get("media_type") == MEDIA_TYPE_BUILDKIT_CACHE:
            raise HubError("BuildKit cache writes require NativePackageClient.push_cache with an explicit package")
        source = Path(path)
        if not source.is_file():
            raise HubError(f"upload source is not a file: {source}")
        digest = digest_file(source)
        size = source.stat().st_size
        fp = fingerprint(source) if resume else None

        session_id: str | None = None
        offset = 0

        if resume and fp is not None:
            record = read_transfer(digest)
            if record is not None and record.get("path_fingerprint") == fp and record.get("digest") == digest:
                candidate = record.get("session_id")
                if isinstance(candidate, str) and candidate:
                    probed = self._probe_upload_offset(candidate, digest)
                    if probed is not None:
                        session_id, offset = candidate, probed
            if session_id is None:
                delete_transfer(digest)

        if session_id is None:
            started = self._json_request("POST", "/uploads", {"digest": digest})
            if started.get("completed"):
                if not started.get("registered"):
                    raise HubError(
                        f"blob {digest} exists in hub storage but is not registered as a layer; "
                        "resolve the orphaned blob before pushing again"
                    )
                registration = started.get("registration")
                if not isinstance(registration, dict):
                    registration = self.get_layer(digest)
                _verify_existing_registration(digest, metadata, registration)
                if resume:
                    delete_transfer(digest)
                return {"blob_digest": digest, "already_present": True, "registered": True}
            session_id = started.get("session_id")
            if not isinstance(session_id, str) or not session_id:
                raise HubError("hub did not return an upload session id")
            offset = int(started.get("received_bytes") or 0)
            if resume and fp is not None:
                write_transfer(
                    {"digest": digest, "path_fingerprint": fp, "session_id": session_id, "acknowledged_offset": offset}
                )

        if offset > size:
            raise HubError(f"upload session offset {offset} exceeds local file size {size} for {source}")

        self._upload_chunks(session_id, source, offset, size, digest, fp, resume)

        try:
            with self._open(
                "PUT",
                f"/uploads/{session_id}",
                body=json.dumps(metadata).encode("utf-8"),
                content_type="application/json",
                headers={"Upload-Offset": str(size)},
            ) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise self._wrap_http_error(exc, "PUT", f"/uploads/{session_id}") from exc
        try:
            result = json.loads(raw) if raw else {}
        except json.JSONDecodeError as exc:
            raise HubError(f"malformed JSON response from hub for PUT /uploads/{session_id}") from exc
        if resume:
            delete_transfer(digest)
        return result

    def _upload_chunks(
        self,
        session_id: str,
        source: Path,
        offset: int,
        size: int,
        digest: str,
        fp: str | None,
        resume: bool,
    ) -> None:
        conflict_retries = 0
        with source.open("rb") as handle:
            while offset < size:
                handle.seek(offset)
                chunk = handle.read(_UPLOAD_CHUNK)
                if not chunk:
                    break
                try:
                    with self._open(
                        "PATCH",
                        f"/uploads/{session_id}",
                        body=chunk,
                        content_type="application/octet-stream",
                        headers={"Upload-Offset": str(offset)},
                    ) as resp:
                        raw = resp.read()
                except urllib.error.HTTPError as exc:
                    if exc.code == 409 and conflict_retries < _MAX_UPLOAD_CONFLICT_RETRIES:
                        conflict_retries += 1
                        offset = self._reconcile_conflict(exc, size, session_id, digest, fp, resume)
                        continue
                    raise self._wrap_http_error(exc, "PATCH", f"/uploads/{session_id}") from exc
                try:
                    payload = json.loads(raw) if raw else {}
                except json.JSONDecodeError as exc:
                    raise HubError("malformed PATCH response from hub") from exc
                expected = offset + len(chunk)
                received = payload.get("received_bytes")
                if received != expected:
                    raise HubError(f"upload offset diverged from hub: expected {expected}, hub reported {received!r}")
                offset = received
                conflict_retries = 0
                if resume and fp is not None:
                    write_transfer(
                        {
                            "digest": digest,
                            "path_fingerprint": fp,
                            "session_id": session_id,
                            "acknowledged_offset": offset,
                        }
                    )

    def _reconcile_conflict(
        self,
        exc: urllib.error.HTTPError,
        size: int,
        session_id: str,
        digest: str,
        fp: str | None,
        resume: bool,
    ) -> int:
        server_offset = exc.headers.get("Upload-Offset") if exc.headers is not None else None
        if server_offset is None:
            raise self._wrap_http_error(exc, "PATCH", f"/uploads/{session_id}") from exc
        try:
            new_offset = int(server_offset)
        except ValueError as parse_exc:
            raise HubError(f"hub returned a malformed Upload-Offset header: {server_offset!r}") from parse_exc
        if not 0 <= new_offset <= size:
            raise HubError(f"hub reported an out-of-range Upload-Offset: {new_offset}") from exc
        if resume and fp is not None:
            write_transfer(
                {
                    "digest": digest,
                    "path_fingerprint": fp,
                    "session_id": session_id,
                    "acknowledged_offset": new_offset,
                }
            )
        return new_offset
