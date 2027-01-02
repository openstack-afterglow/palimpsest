"""Site settings. Every identifier, route and approval bound comes from one private JSON file, never from source."""

import hashlib
import json
import re
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path

SCHEMA = "palimpsest.image-vs-layer.v1"
HOST = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@-]{0,252}")
UUIDS = ("network_id", "volume_type_id", "base_image_id", "consumer_flavor_id", "builder_flavor_id")


def _time(value):
    moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if moment.tzinfo is None:
        raise ValueError(f"time needs a UTC offset: {value}")
    return moment.timestamp()


@dataclass(frozen=True)
class Settings:
    cloud: str
    project_id: str
    network_id: str
    volume_type_id: str
    volume_type_name: str
    base_image_id: str
    consumer_flavor_id: str
    builder_flavor_id: str
    max_vms: int  # approved number of simultaneous consumer VMs
    approved_until: float
    reserved_windows: tuple  # ((start, end), ...) in which no campaign may run
    ceph_hops: tuple  # SSH hosts, outermost first; empty runs ceph_exec on this machine
    ceph_exec: tuple
    ceph_client: str
    volume_pool: str
    allowed_health_warnings: tuple
    lock_file: Path | None
    interface: str  # which endpoints of the service catalog to use
    gpu_base_image_id: str | None  # the OS image of `gpu`; it must contain the NVIDIA driver
    gpu_flavor_id: str | None

    def fingerprint(self):
        """What must stay the same when a campaign is resumed. A renewed approval or another lock file may differ."""
        bounds = {"approved_until", "reserved_windows", "max_vms", "lock_file"}
        kept = {k: v for k, v in vars(self).items() if k not in bounds}
        return hashlib.sha256(json.dumps(kept, sort_keys=True).encode()).hexdigest()

    def for_gpu(self):
        """The same site with the GPU image and flavor for every arm."""
        if not (self.gpu_base_image_id and self.gpu_flavor_id):
            raise ValueError("the settings need gpu_base_image_id and gpu_flavor_id")
        return replace(self, base_image_id=self.gpu_base_image_id, consumer_flavor_id=self.gpu_flavor_id)

    def check_window(self, start, end):
        if not start < end <= self.approved_until:  # also refuses NaN
            raise ValueError("the campaign must have a positive length and end before approved_until")
        if any(start < closed and opened < end for opened, closed in self.reserved_windows):
            raise ValueError("the campaign overlaps a reserved window")


def parse(raw):
    raw = dict(raw)
    if raw.pop("schema", None) != SCHEMA:
        raise ValueError(f"schema must be {SCHEMA}")
    defaults = {
        "cloud": "openstack",
        "reserved_windows": [],
        "ceph_hops": [],
        "ceph_exec": [],
        "ceph_client": "cinder",
        "volume_pool": "volumes",
        "allowed_health_warnings": [],
        "lock_file": None,
        "interface": "public",
        "gpu_base_image_id": None,
        "gpu_flavor_id": None,
    }
    fields = set(Settings.__dataclass_fields__)
    if unknown := set(raw) - fields:
        raise ValueError(f"unknown settings: {sorted(unknown)}")
    if missing := fields - set(raw) - set(defaults):
        raise ValueError(f"missing settings: {sorted(missing)}")
    row = {**defaults, **raw}
    for name in ("reserved_windows", "ceph_hops", "ceph_exec", "allowed_health_warnings"):
        if not isinstance(row[name], list):
            raise ValueError(f"{name} must be a list")
    for name in UUIDS:
        row[name] = str(uuid.UUID(row[name]))
    for name in ("gpu_base_image_id", "gpu_flavor_id"):
        row[name] = str(uuid.UUID(row[name])) if row[name] else None
    row["project_id"] = uuid.UUID(row["project_id"]).hex
    if type(row["max_vms"]) is not int or row["max_vms"] < 1:
        raise ValueError("max_vms must be a positive integer")
    if not all(isinstance(hop, str) and HOST.fullmatch(hop) for hop in row["ceph_hops"]):
        raise ValueError("ceph_hops must be plain SSH host names")
    if row["interface"] not in ("public", "internal"):
        raise ValueError("interface must be public or internal")
    row["approved_until"] = _time(row["approved_until"])
    row["reserved_windows"] = tuple((_time(a), _time(b)) for a, b in row["reserved_windows"])
    if any(a >= b for a, b in row["reserved_windows"]):
        raise ValueError("a reserved window ends before it starts")
    for name in ("ceph_hops", "ceph_exec", "allowed_health_warnings"):
        row[name] = tuple(row[name])
    row["lock_file"] = Path(row["lock_file"]).expanduser() if row["lock_file"] else None
    return Settings(**row)


def load(path):
    return parse(json.loads(Path(path).read_text()))
