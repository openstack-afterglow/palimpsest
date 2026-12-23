"""Admission and guest input for `runtime_mode="oci-root"`: the composed image is the VM's `/`.

`runtime_mode` selects how a guest runs the layer stack. It is separate from `spec["mode"]`, which
records layer provenance (`oci-chroot` or `application`) and keeps its exact meaning everywhere.

* `oci-chroot` (default): an Ubuntu base boots, cloud-init starts the runner, the workload is
  chrooted. A request or stored row WITHOUT the key means this mode; the key is never written for it.
* `oci-root` (opt-in): a credential-free carrier image boots, its PID 1 fetches and verifies the
  layers, composes OverlayFS and switches the actual root. There is no cloud-init and no runner in
  the user data, and there is never a fallback to `oci-chroot`.

Everything here runs before the first provider allocation or is a pure function of stored values.
Nothing in this module proves that a carrier boots: that is a separate, live qualification.
"""

from __future__ import annotations

import json
import re
from uuid import UUID

from fastapi import HTTPException
from palimpsest_local.oci_image import RESERVED_PATH_POLICY_ID

OCI_CHROOT = "oci-chroot"
OCI_ROOT = "oci-root"
RUNTIME_MODES = (OCI_CHROOT, OCI_ROOT)
# The one directory of the composed root that belongs to the carrier (tools, SSH, retained state).
# The image converter refuses this tree in every layer under RESERVED_PATH_POLICY_ID.
RESERVED_ROOT = "/.palimpsest"
CARRIER_CONTRACT = "palimpsest.instance.oci-root.carrier.v1"
BOOTSTRAP_SCHEMA = "palimpsest.instance.oci-root.bootstrap.v1"
CARRIER_KEYS = frozenset({"architecture", "os_type", "os_hash_algo", "os_hash_value", "contract"})
MAX_CARRIERS = 16
WRITABLE_STORAGE = "guest-private boot-disk filesystem holding the composed root's upper layer"


def selected(spec) -> bool:
    """Whether a request or stored spec selects `oci-root`. An absent key is `oci-chroot`."""
    chosen = spec.get("runtime_mode", OCI_CHROOT)
    if chosen not in RUNTIME_MODES:
        # Written by a newer Hub: never guess a guest contract for it.
        raise HTTPException(409, "Instance runtime mode is not supported by this Hub version")
    return chosen == OCI_ROOT


def projected(spec) -> str:
    """Read-only view; an unknown stored value is shown as stored rather than hidden."""
    chosen = spec.get("runtime_mode", OCI_CHROOT)
    return chosen if isinstance(chosen, str) else OCI_CHROOT


def normalized(req: dict) -> dict:
    """Drop the default so that digests and stored rows of `oci-chroot` requests stay as they were."""
    if req.get("runtime_mode", OCI_CHROOT) == OCI_CHROOT and "runtime_mode" in req:
        return {key: item for key, item in req.items() if key != "runtime_mode"}
    return req


def validate_carriers(value: dict) -> dict:
    """Configuration check for `palimpsest_hub_instance_oci_root_carriers` (Glance image id → pin)."""
    if not isinstance(value, dict) or len(value) > MAX_CARRIERS:
        raise ValueError(f"at most {MAX_CARRIERS} content-pinned oci-root carrier images are allowed")
    for identity, record in value.items():
        if (
            not isinstance(identity, str)
            or not isinstance(record, dict)
            or set(record) != CARRIER_KEYS
            or any(not isinstance(item, str) for item in record.values())
        ):
            raise ValueError("oci-root carrier requires architecture, os_type, immutable Glance hash and contract")
        try:
            canonical = str(UUID(identity)) == identity
        except ValueError:
            canonical = False
        size = {"sha256": 64, "sha512": 128}.get(record["os_hash_algo"])
        if (
            not canonical
            or record["architecture"] != "x86_64"
            or record["os_type"] != "linux"
            or size is None
            or re.fullmatch(r"[0-9a-f]{" + str(size) + r"}", record["os_hash_value"]) is None
            or record["contract"] != CARRIER_CONTRACT
        ):
            raise ValueError("oci-root carrier image identity, content pin or contract is invalid")
    return value


def carriers(settings) -> dict:
    return getattr(settings, "palimpsest_hub_instance_oci_root_carriers", None) or {}


def refuse_combination(req) -> str | None:
    """The reason a request can never run as `oci-root`, whatever the operator configured."""
    if req.get("runtime_mode", OCI_CHROOT) != OCI_ROOT:
        return None
    if req.get("gpu_profile") is not None:
        return "runtime_mode=oci-root excludes gpu_profile until a GPU carrier is qualified"
    if req.get("cluster_profile") is not None or req.get("cluster_server_id") is not None:
        return "runtime_mode=oci-root excludes cluster profiles"
    if req.get("lifecycle", "service") != "service":
        return "runtime_mode=oci-root supports lifecycle=service only"
    if req.get("volumes") is not None:
        return "runtime_mode=oci-root excludes managed volumes"
    return None


def admit_request(req, settings) -> None:
    """Request-level refusal: no SQL write, no quota read, no provider call has happened yet."""
    configured = carriers(settings)
    if not selected(req):
        if req["image_id"] in configured:
            raise HTTPException(422, "An oci-root carrier image boots only with runtime_mode=oci-root")
        return
    reason = refuse_combination(req)
    if reason is not None:
        raise HTTPException(422, reason)
    if not configured:
        raise HTTPException(
            422,
            "runtime_mode=oci-root is not available: no operator-qualified carrier image is configured; "
            "nothing was allocated and oci-chroot was not substituted",
        )
    if req["image_id"] not in configured:
        raise HTTPException(422, "runtime_mode=oci-root requires image_id to be an operator-qualified carrier image")


def _converted(layer) -> bool:
    """Whether the build worker recorded the converter's receipt for exactly this layer's bytes."""
    conversion = (layer.get("source") or {}).get("conversion") if isinstance(layer, dict) else None
    receipt = conversion.get("receipt") if isinstance(conversion, dict) else None
    digest = layer.get("digest") if isinstance(layer, dict) else None
    return isinstance(receipt, dict) and digest is not None and receipt.get("image_digest") == digest


def require_image(mode, job, source) -> None:
    """Refuse a stack that is not proven free of the carrier's reserved directory.

    The proof is the converter's own record in the completed image job: a layer whose receipt names
    its digest is the output of the layer intake that rejects `.palimpsest` members
    (`oci_converter`, category `oci-reserved-path`). The build worker records these receipts and
    descriptors only; it does not write the policy identifier into `metadata.image`, so its absence
    is not a refusal. A producer that does declare a policy must declare this one. The Hub does not
    open layer bytes here; the guest checks the mounted lowers again before it switches root.
    """
    if mode != OCI_CHROOT:
        raise HTTPException(422, "runtime_mode=oci-root requires OCI image-job layers, not application layers")
    if source is not None:
        retained = source.spec_json.get("oci_root")
        if not isinstance(retained, dict) or retained.get("reserved_root") != RESERVED_ROOT:
            raise HTTPException(422, "runtime_mode=oci-root can reuse only an instance that was admitted as oci-root")
        return
    manifest = (job.result_json or {}).get("manifest") if job is not None else None
    metadata = manifest.get("source", {}).get("metadata") if isinstance(manifest, dict) else None
    image = metadata.get("image") if isinstance(metadata, dict) else None
    layers = manifest.get("layers") if isinstance(manifest, dict) else None
    if (
        not isinstance(image, dict)
        or image.get("reserved_path_policy", RESERVED_PATH_POLICY_ID) != RESERVED_PATH_POLICY_ID
        or not isinstance(layers, list)
        or not layers
        or [layer.get("digest") if isinstance(layer, dict) else None for layer in layers] != list(job.output_digests)
        or not all(_converted(layer) for layer in layers)
    ):
        raise HTTPException(
            422,
            "runtime_mode=oci-root requires an image job whose layers are proven free of the reserved "
            + RESERVED_ROOT
            + " directory; rebuild the image",
        )


def qualified(spec, settings) -> dict:
    """The carrier binding stored with the row and compared again before every allocation."""
    record = carriers(settings).get(spec["image_id"])
    if record is None:
        raise HTTPException(422, "oci-root carrier image is not operator-qualified")
    try:
        validate_carriers({spec["image_id"]: dict(record)})
    except (ValueError, TypeError):
        raise HTTPException(422, "oci-root carrier qualification is invalid") from None
    return {
        "contract": record["contract"],
        "reserved_root": RESERVED_ROOT,
        "carrier": {"image_id": spec["image_id"], **{key: record[key] for key in sorted(CARRIER_KEYS - {"contract"})}},
    }


# What the guest must find free on the grown state partition, beyond the layers and the upper:
# `hub_instance_root.CAPACITY_MARGIN`. The guest refuses the first boot below it.
GUEST_CAPACITY_MARGIN = 256 * 1024**2
# What a boot volume loses before the guest can count it. Measured with the carrier's own
# `mke2fs` arguments and `resize2fs` for 2 to 64 GiB volumes: the grown ext4 keeps 3.2 to 3.5 % of
# the partition for inode tables and group metadata (it inherits the dense inode ratio of the
# minimal file system the carrier ships), plus 161 MiB of boot partition and partition table,
# 16 MiB that ext4 withholds from `f_bavail`, and the files PID 1 itself keeps. 4 % and 256 MiB
# cover all measured sizes with between 90 MiB (2 GiB) and 650 MiB (64 GiB) to spare.
VOLUME_OVERHEAD_DIVISOR = 25
VOLUME_OVERHEAD_FIXED = 256 * 1024**2


def guest_capacity(boot_gib: int) -> int:
    """Bytes of a boot volume that the Hub counts on for layers, the upper and the guest's margin."""
    volume = boot_gib * 1024**3
    return volume - -(-volume // VOLUME_OVERHEAD_DIVISOR) - VOLUME_OVERHEAD_FIXED


def capacity_needed(spec) -> int:
    """The guest's own first-boot requirement (`hub_instance_root.capacity_needed`), from the request."""
    return sum(layer["size_bytes"] for layer in spec["layers"]) + spec["writable_gib"] * 1024**3 + GUEST_CAPACITY_MARGIN


def minimum_boot_gib(spec) -> int:
    needed = capacity_needed(spec)
    # x - x/25 - fixed >= needed; the estimate is then corrected for the rounding.
    boot = max(
        1, -(-(needed + VOLUME_OVERHEAD_FIXED) * VOLUME_OVERHEAD_DIVISOR // ((VOLUME_OVERHEAD_DIVISOR - 1) * 1024**3))
    )
    while guest_capacity(boot) < needed:
        boot += 1
    while boot > 1 and guest_capacity(boot - 1) >= needed:
        boot -= 1
    return boot


def require_capacity(spec) -> None:
    """Refuse before allocation what the guest would refuse after it.

    Layer bytes and the upper both live on the boot volume, next to the carrier's boot partition
    and the file system's own metadata. The arithmetic mirrors the guest's check
    (`guest_disk_capacity_insufficient`) and is compared with it over a range of sizes in
    `tests/test_instance_oci_root.py`.
    """
    if capacity_needed(spec) > guest_capacity(spec["boot_gib"]):
        raise HTTPException(
            422,
            "Boot volume is too small for the oci-root layers, writable capacity and carrier; "
            f"boot_gib must be at least {minimum_boot_gib(spec)} for this image and writable_gib",
        )


def base_images(spec, settings) -> dict:
    """Content pins for `provider_inputs`. Unchanged object for `oci-chroot`."""
    pinned = settings.palimpsest_hub_instance_base_images
    if not selected(spec):
        return pinned
    carrier = spec["oci_root"]["carrier"]
    return {**pinned, carrier["image_id"]: {key: item for key, item in carrier.items() if key != "image_id"}}


def render_user_data(guest: dict, spec: dict) -> str:
    """One JSON document for the carrier's PID 1. No cloud-config, no code, no shell."""
    document = {
        "schema": BOOTSTRAP_SCHEMA,
        "contract": spec["oci_root"]["contract"],
        "reserved_root": spec["oci_root"]["reserved_root"],
        "spec": {**guest, "runtime_mode": OCI_ROOT, "name": spec["name"]},
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"
