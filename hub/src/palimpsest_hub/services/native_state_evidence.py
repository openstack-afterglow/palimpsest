"""Native evidence encoding; a local receipt can never authorize an effect."""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import os
import re
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from palimpsest_local.cloud_env import CloudEnvError
from palimpsest_local.native_material import IDENTIFIER, private_bytes, private_directory, write_private_at

_SHA256 = re.compile(r"sha256:[0-9a-f]{64}", re.ASCII)
_REQUEST_ID = re.compile(r"(?:req-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", re.ASCII)
_DOMAIN = "palimpsest.native.v1"


class NativeEvidenceError(RuntimeError):
    """Evidence not usable; preserve the durable fence."""


def canonical_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest(value: object) -> str:
    return "sha256:" + hashlib.sha256(canonical_json(value)).hexdigest()


@dataclass(frozen=True, slots=True)
class JournalBinding:
    installation: str
    environment: str
    project: str
    run: str
    purpose: str
    field_version: int
    epoch: int

    def aad(self, key_id: str) -> bytes:
        if self.purpose not in {"command", "correlation_nonce"} or min(self.field_version, self.epoch) < 1:
            raise NativeEvidenceError("native journal binding is unsupported; HOLD")
        return canonical_json({"domain": _DOMAIN, "version": 1, "key_id": key_id, **asdict(self)})

    def encode(self, value: str | list[str]) -> bytes:
        if self.purpose == "correlation_nonce":
            valid = isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32,64}", value) is not None
        else:
            valid = (
                isinstance(value, list)
                and 0 < len(value) <= 128
                and bool(value[0])
                and all(isinstance(item, str) and "\0" not in item and len(item.encode()) <= 4096 for item in value)
                and sum(len(item.encode()) for item in value) <= 16384
            )
        if not valid:
            raise NativeEvidenceError("native evidence field is unsupported; HOLD")
        return canonical_json(value)


@dataclass(frozen=True, slots=True)
class JournalKey:
    material: bytes
    epoch: int
    cutoff: int | None = None  # SQL-audited greatest eligible field version for a retired key


class JournalCipher:
    def __init__(self, active: str, keys: dict[str, JournalKey]):
        if (
            active not in keys
            or keys[active].cutoff is not None
            or any(
                not IDENTIFIER.fullmatch(name)
                or len(key.material) != 32
                or key.epoch < 1
                or (name != active and (key.cutoff is None or key.epoch >= keys[active].epoch))
                for name, key in keys.items()
            )
        ):
            raise NativeEvidenceError("invalid native journal key configuration")
        self.active = active
        self.keys = dict(keys)

    def encrypt(self, binding: JournalBinding, value: str | list[str]) -> dict:
        key = self.keys[self.active]
        if key.epoch != binding.epoch:
            raise NativeEvidenceError("native journal key epoch differs; HOLD")
        nonce = secrets.token_bytes(12)
        box = AESGCM(key.material).encrypt(nonce, binding.encode(value), binding.aad(self.active))
        return {"version": 1, "key_id": self.active, "box": base64.b64encode(nonce + box).decode("ascii")}

    def decrypt(self, binding: JournalBinding, envelope: dict) -> str | list[str]:
        try:
            if (
                set(envelope) != {"version", "key_id", "box"}
                or type(envelope["version"]) is not int
                or envelope["version"] != 1
            ):
                raise ValueError
            key_id = envelope["key_id"]
            key = self.keys[key_id]
            if key.epoch != binding.epoch or (key.cutoff is not None and binding.field_version > key.cutoff):
                raise ValueError
            if len(envelope["box"]) > 150_000:
                raise ValueError
            box = base64.b64decode(envelope["box"], validate=True)
            if len(box) < 28:
                raise ValueError
            plain = AESGCM(key.material).decrypt(box[:12], box[12:], binding.aad(key_id))
            value = json.loads(plain)
            if binding.encode(value) != plain:
                raise ValueError
            return value
        except (ValueError, KeyError, TypeError, binascii.Error, InvalidTag, RecursionError):
            raise NativeEvidenceError("native journal evidence is not authenticated; HOLD") from None


@dataclass(frozen=True, slots=True)
class EffectReceipt:
    installation: str
    environment: str
    operation: str
    fence: int
    effect: int
    controller: str
    binding_digest: str
    provider_request_id: str | None
    resource_id: str | None
    response_class: str

    def encode(self) -> bytes:
        try:
            for value in (self.installation, self.environment, self.operation, self.resource_id):
                if value is not None and str(UUID(value)) != value:
                    raise ValueError
            if (
                any(value is None for value in (self.installation, self.environment, self.operation))
                or type(self.fence) is not int
                or type(self.effect) is not int
                or not 1 <= self.fence <= 2**63 - 1
                or not 1 <= self.effect <= 2**31 - 1
                or not IDENTIFIER.fullmatch(self.controller)
                or not _SHA256.fullmatch(self.binding_digest)
                or (self.provider_request_id is not None and not _REQUEST_ID.fullmatch(self.provider_request_id))
                or self.response_class not in {"assigned", "confirmed", "absent", "uncertain"}
                or (self.response_class == "assigned" and self.resource_id is None)
            ):
                raise ValueError
        except (TypeError, ValueError, AttributeError):
            raise NativeEvidenceError("native response receipt failed its field allowlist; HOLD") from None
        return (
            canonical_json(
                {"schema": "palimpsest.native-effect-receipt.v1", **asdict(self), "observed_us": time.time_ns() // 1000}
            )
            + b"\n"
        )


@dataclass(frozen=True, slots=True)
class MountBinding:
    device: str
    fs_type: str
    source: str
    root: str

    @classmethod
    def load(cls, path: Path) -> MountBinding:
        try:
            data = json.loads(private_bytes(path, maximum=8192))
            if (
                not isinstance(data, dict)
                or set(data) != {"device", "fs_type", "source", "root"}
                or any(not isinstance(value, str) or not value or "\0" in value for value in data.values())
                or not re.fullmatch(r"[0-9]+:[0-9]+", data["device"])
                or not data["root"].startswith("/")
                or data["fs_type"] not in {"ceph", "fuse.ceph", "ext4", "xfs"}
            ):
                raise ValueError
            return cls(**data)
        except (CloudEnvError, ValueError, OSError, RecursionError):
            raise NativeEvidenceError("native receipt mount binding unavailable; HOLD") from None

    @staticmethod
    def _unescape(value: str) -> str:
        return re.sub(r"\\(040|011|012|134)", lambda match: chr(int(match.group(1), 8)), value)

    def verify(self, directory: Path, held: int) -> None:
        with Path("/proc/self/mountinfo").open(encoding="utf-8") as mountinfo:
            self._verify_table(directory, os.fstat(held).st_dev, mountinfo)
        current = directory.stat(follow_symlinks=False)
        opened = os.fstat(held)
        if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
            raise NativeEvidenceError("native receipt mount changed during validation; HOLD")

    def _verify_table(self, directory: Path, device: int, lines) -> None:
        matches = []
        for line in lines:
            prefix, separator, suffix = line.partition(" - ")
            before, after = prefix.split(), suffix.split()
            if not separator or len(before) < 6 or len(after) < 3:
                raise NativeEvidenceError("native receipt mount table unavailable; HOLD")
            mount = Path(self._unescape(before[4]))
            if directory in mount.parents:
                raise NativeEvidenceError("native receipt path includes a nested mount; HOLD")
            if mount == directory:
                if "rw" not in before[5].split(","):
                    raise NativeEvidenceError("native receipt bind is not writable; HOLD")
                matches.append(MountBinding(before[2], after[0], self._unescape(after[1]), self._unescape(before[3])))
        if matches != [self] or self.device != f"{os.major(device)}:{os.minor(device)}":
            raise NativeEvidenceError("native receipt path differs from the verified mount; HOLD")


class ReceiptSpool:
    """Bounded local response evidence. Construction takes the verified deployment path."""

    def __init__(self, directory: Path, mount: MountBinding, *, limit: int = 1024):
        if type(limit) is not int or not 1 <= limit <= 4096:
            raise ValueError("invalid native receipt spool limit")
        self.directory = directory
        self.mount = mount
        self.limit = limit

    def preflight(self) -> None:
        try:
            with private_directory(self.directory) as held:
                self.mount.verify(self.directory, held)
                self._space(held)
                os.fsync(held)
        except (CloudEnvError, OSError):
            raise NativeEvidenceError("native receipt spool unavailable; HOLD") from None

    def _space(self, held: int) -> None:
        # Stop enumerating at the configured ceiling. Never prune unresolved evidence.
        with os.scandir(held) as entries:
            if sum(1 for _ in zip(range(self.limit), entries, strict=False)) >= self.limit:
                raise NativeEvidenceError("native receipt spool full; HOLD")
        usage = os.fstatvfs(held)
        if usage.f_bavail * usage.f_frsize < 1024 * 1024 or usage.f_favail == 0:
            raise NativeEvidenceError("native receipt spool lacks durable space; HOLD")

    def record(self, receipt: EffectReceipt) -> str:
        data = receipt.encode()
        name = f"{receipt.operation}-{receipt.fence}-{receipt.effect}.json"
        try:
            with private_directory(self.directory) as held:
                self.mount.verify(self.directory, held)
                self._space(held)
                write_private_at(held, name, data)
        except (CloudEnvError, OSError):
            raise NativeEvidenceError("native response receipt could not be published; HOLD") from None
        return "sha256:" + hashlib.sha256(data).hexdigest()
