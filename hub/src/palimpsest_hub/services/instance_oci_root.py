"""Admission and guest input for `runtime_mode="oci-root"`: the composed image is the VM's `/`.

`runtime_mode` selects how a guest runs the layer stack. It is separate from `spec["mode"]`, which
records layer provenance (`oci-chroot` or `application`) and keeps its exact meaning everywhere.

* `oci-chroot` (default): an Ubuntu base boots, cloud-init starts the runner, the workload is
  chrooted. A request or stored row WITHOUT the key means this mode; the key is never written for it.
* `oci-root` (opt-in): a credential-free carrier image boots, its PID 1 fetches and verifies the
  layers, composes OverlayFS and switches the actual root. There is no cloud-init and no runner in
  the user data, and there is never a fallback to `oci-chroot`.

A GPU is available to `oci-root` only through a GPU carrier: a carrier record that also names the
NVIDIA driver its disk ships (`gpu_driver_version`) and the size of that disk (`disk_bytes`), and a
GPU profile whose `image_id` is that carrier and whose `driver_version` is that driver. Any other
combination is refused before quota is read. `oci-chroot` GPU profiles (their image is a base image)
are not read, changed or reinterpreted here.

Everything here runs before the first provider allocation or is a pure function of stored values.
Nothing in this module proves that a carrier boots or that a GPU computes: those are separate, live
qualifications.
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
# An operator may opt in only for the exact pin of a carrier built with optional stop_signal support.
STOP_SIGNAL_FEATURE = "supports_stop_signal"
# The content pin of a carrier, as `provider_inputs` compares it with Glance.
PIN_KEYS = ("architecture", "os_hash_algo", "os_hash_value", "os_type")
# A GPU carrier names both or neither: the driver on its read-only driver partition (PID 1 refuses
# a request for another version) and the size of its disk image, in bytes as a decimal string.
GPU_CARRIER_KEYS = frozenset({"gpu_driver_version", "disk_bytes"})
# `hub_instance_carrier_build`: 1 MiB before the first partition, 160 MiB `PAL-BOOT`, 64 MiB
# `PAL-STATE`. A larger carrier disk has that much more in front of the state partition.
CARRIER_BASELINE_BYTES = 225 * 1024**2
MAX_CARRIER_BYTES = 64 * 1024**3
MAX_CARRIERS = 16
_DRIVER_VERSION = re.compile(r"[0-9]{3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?\Z")
_DISK_BYTES = re.compile(r"[1-9][0-9]{0,11}\Z")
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
            or set(record) - {STOP_SIGNAL_FEATURE} not in (CARRIER_KEYS, CARRIER_KEYS | GPU_CARRIER_KEYS)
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
        if STOP_SIGNAL_FEATURE in record and record[STOP_SIGNAL_FEATURE] != "true":
            raise ValueError("oci-root carrier supports_stop_signal must be the string true or omitted")
        if "gpu_driver_version" in record and (
            _DRIVER_VERSION.fullmatch(record["gpu_driver_version"]) is None
            or _DISK_BYTES.fullmatch(record["disk_bytes"]) is None
            or not CARRIER_BASELINE_BYTES < int(record["disk_bytes"]) <= MAX_CARRIER_BYTES
            or int(record["disk_bytes"]) % 512
        ):
            raise ValueError("oci-root GPU carrier requires its exact driver version and disk size in bytes")
    return value


def carriers(settings) -> dict:
    return getattr(settings, "palimpsest_hub_instance_oci_root_carriers", None) or {}


def gpu_driver(record) -> str | None:
    """The NVIDIA driver version a carrier record declares, or None for a carrier without a driver."""
    return record.get("gpu_driver_version") if isinstance(record, dict) else None


def reserved_bytes(carrier) -> int:
    """What a carrier disk holds in front of the state partition beyond the CPU carrier's layout.

    `carrier` is a configured record or the binding stored with a row. A CPU carrier has no
    `disk_bytes` and reserves nothing more; a GPU carrier's driver partition is counted in full.
    """
    size = carrier.get("disk_bytes") if isinstance(carrier, dict) else None
    return max(0, int(size) - CARRIER_BASELINE_BYTES) if size is not None else 0


def gpu_binding_error(profile: dict, record) -> str | None:
    """Why a GPU profile whose image is this carrier cannot be used, or None when it is bound.

    The same rule for the configuration check and for every request: the carrier must ship a
    driver, the profile must name exactly that version, and it cannot ask for more devices than
    its PCI aliases pass through.
    """
    shipped = gpu_driver(record)
    if shipped is None:
        return "GPU profile names an oci-root carrier that ships no GPU driver"
    if profile["driver_version"] != shipped:
        return "GPU profile driver_version differs from the driver its oci-root GPU carrier ships"
    forms = [profile["pci_alias"], *profile.get("pci_alias_alternatives", [])]
    granted = min(sum(int(item.rsplit(":", 1)[1]) for item in form.split(",")) for form in forms)
    if profile["device_count"] > granted:
        return "GPU profile device_count exceeds the devices its PCI aliases pass through"
    return None


def _profile(req, settings):
    """The validated operator profile a request names. 422 when it is not qualified."""
    from palimpsest_hub.config import InstanceGpuProfile

    configured = (getattr(settings, "palimpsest_hub_instance_gpu_profiles", None) or {}).get(req["gpu_profile"])
    if configured is None:
        raise HTTPException(422, "GPU profile is not operator-qualified")
    try:
        return InstanceGpuProfile.model_validate(
            configured.model_dump() if isinstance(configured, InstanceGpuProfile) else configured
        )
    except ValueError:
        raise HTTPException(422, "GPU profile qualification is invalid") from None


def bound_gpu(req, project, settings):
    """The profile of an `oci-root` GPU request, bound to the request's carrier, or a refusal.

    Decided from the request and the configuration alone: it runs before quota is read and again
    under the admission lock and before each allocation.
    """
    profile = _profile(req, settings)
    if project not in profile.project_ids:
        raise HTTPException(403, "GPU profile is not qualified for the exact caller project")
    record = carriers(settings).get(req["image_id"])
    if gpu_driver(record) is None:
        raise HTTPException(
            422,
            "runtime_mode=oci-root with gpu_profile requires an operator-qualified GPU carrier image; "
            "this carrier ships no GPU driver and nothing was allocated",
        )
    if req["image_id"] != profile.image_id or req["flavor_id"] != profile.flavor_id:
        raise HTTPException(422, "GPU profile requires its exact oci-root GPU carrier image and flavor")
    reason = gpu_binding_error(profile.model_dump(), record)
    if reason is not None:
        raise HTTPException(422, reason)
    return profile


def qualified_gpu(spec, project, settings) -> dict:
    """The GPU qualification stored with an `oci-root` row; the carrier is its content-pinned guest.

    Same keys as an `oci-chroot` GPU row. `base_image` is the carrier's content pin, which
    `provider_inputs` compares with Glance and with `base_images()`.
    """
    if spec["mode"] != OCI_CHROOT:
        raise HTTPException(422, "GPU profile requires its exact OCI guest image and flavor")
    profile = bound_gpu(spec, project, settings)
    record = carriers(settings)[spec["image_id"]]
    try:
        validate_carriers({spec["image_id"]: dict(record)})
    except (ValueError, TypeError):
        raise HTTPException(422, "oci-root carrier qualification is invalid") from None
    return {
        **profile.model_dump(exclude={"project_ids"}),
        "project_id": project,
        "base_image": {key: record[key] for key in PIN_KEYS},
    }


def refuse_combination(req) -> str | None:
    """The reason a request can never run as `oci-root`, whatever the operator configured."""
    if req.get("runtime_mode", OCI_CHROOT) != OCI_ROOT:
        return None
    if req.get("cluster_profile") is not None or req.get("cluster_server_id") is not None:
        return "runtime_mode=oci-root excludes cluster profiles"
    if req.get("lifecycle", "service") != "service":
        return "runtime_mode=oci-root supports lifecycle=service only"
    if req.get("volumes") is not None:
        return "runtime_mode=oci-root excludes managed volumes"
    return None


def admit_request(req, settings, project=None) -> None:
    """Request-level refusal: no SQL write, no quota read, no provider call has happened yet.

    `project` is the caller's project; a GPU request cannot be admitted without it.
    """
    configured = carriers(settings)
    if not selected(req):
        if req["image_id"] in configured:
            raise HTTPException(422, "An oci-root carrier image boots only with runtime_mode=oci-root")
        if req.get("gpu_profile") is not None and configured:
            named = (getattr(settings, "palimpsest_hub_instance_gpu_profiles", None) or {}).get(req["gpu_profile"])
            image = named.get("image_id") if isinstance(named, dict) else getattr(named, "image_id", None)
            if image in configured:
                # A profile that was qualified for a carrier never selects a base image's runner.
                raise HTTPException(
                    422, "This GPU profile is bound to an oci-root GPU carrier and needs runtime_mode=oci-root"
                )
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
    if req.get("gpu_profile") is not None:
        if req.get("restart") == "unless-stopped":
            raise HTTPException(422, "restart=unless-stopped excludes GPU profiles")
        bound_gpu(req, project, settings)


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


def image_stop_signal(job, source) -> int | None:
    """Read only verified image-job provenance or the value retained from such an instance."""
    if source is not None:
        number = source.spec_json.get("stop_signal")
    else:
        manifest = (job.result_json or {}).get("manifest") or {}
        metadata = manifest.get("source", {}).get("metadata")
        number = metadata.get("stop_signal") if isinstance(metadata, dict) else None
    return number if type(number) is int and 1 <= number <= 64 else None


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
        # Keep the content pin, features and GPU qualification together so requalification
        # detects a changed record before allocation.
        "carrier": {"image_id": spec["image_id"], **{key: record[key] for key in sorted(set(record) - {"contract"})}},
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


def guest_capacity(boot_gib: int, reserved: int = 0) -> int:
    """Bytes of a boot volume that the Hub counts on for layers, the upper and the guest's margin.

    `reserved` is `reserved_bytes()` of the carrier: a GPU carrier's driver partition lies in front
    of the state partition and is taken off in full. The state file system is that much smaller,
    so its own metadata is smaller too and the estimate stays on the safe side.
    """
    volume = boot_gib * 1024**3
    return volume - -(-volume // VOLUME_OVERHEAD_DIVISOR) - VOLUME_OVERHEAD_FIXED - reserved


def capacity_needed(spec) -> int:
    """The guest's own first-boot requirement (`hub_instance_root.capacity_needed`), from the request."""
    return sum(layer["size_bytes"] for layer in spec["layers"]) + spec["writable_gib"] * 1024**3 + GUEST_CAPACITY_MARGIN


def _reserved(spec) -> int:
    return reserved_bytes((spec.get("oci_root") or {}).get("carrier"))


def minimum_boot_gib(spec) -> int:
    needed, reserved = capacity_needed(spec), _reserved(spec)
    # x - x/25 - fixed >= needed; the estimate is then corrected for the rounding.
    boot = max(
        1,
        -(
            -(needed + reserved + VOLUME_OVERHEAD_FIXED)
            * VOLUME_OVERHEAD_DIVISOR
            // ((VOLUME_OVERHEAD_DIVISOR - 1) * 1024**3)
        ),
    )
    while guest_capacity(boot, reserved) < needed:
        boot += 1
    while boot > 1 and guest_capacity(boot - 1, reserved) >= needed:
        boot -= 1
    return boot


def require_capacity(spec) -> None:
    """Refuse before allocation what the guest would refuse after it.

    Layer bytes and the upper both live on the boot volume, next to the carrier's boot partition
    and the file system's own metadata. The arithmetic mirrors the guest's check
    (`guest_disk_capacity_insufficient`) and is compared with it over a range of sizes in
    `tests/test_instance_oci_root.py`.
    """
    if capacity_needed(spec) > guest_capacity(spec["boot_gib"], _reserved(spec)):
        raise HTTPException(
            422,
            "Boot volume is too small for the oci-root layers, writable capacity and carrier; "
            f"boot_gib must be at least {minimum_boot_gib(spec)} for this image and writable_gib",
        )


def require_carrier_size(spec, disk_format, size: int) -> None:
    """A raw Glance image of a GPU carrier has exactly the `disk_bytes` its record declares.

    The capacity rule counts on that number. Glance's content hash already pins the bytes; this
    refuses a record that names another size than the disk that was uploaded, before allocation.
    A carrier without `disk_bytes` (a CPU carrier) and a converted image (qcow2) are not judged.
    """
    declared = ((spec.get("oci_root") or {}).get("carrier") or {}).get("disk_bytes")
    if declared is not None and disk_format == "raw" and size != int(declared):
        raise HTTPException(422, "oci-root GPU carrier image size differs from its qualified disk_bytes")


def base_images(spec, settings) -> dict:
    """Content pins for `provider_inputs`. Unchanged object for `oci-chroot`."""
    pinned = settings.palimpsest_hub_instance_base_images
    if not selected(spec):
        return pinned
    carrier = spec["oci_root"]["carrier"]
    return {**pinned, carrier["image_id"]: {key: carrier[key] for key in PIN_KEYS}}


def guest_gpu(gpu: dict) -> dict:
    """What the GPU carrier's PID 1 verifies: the profile's driver version and device count.

    The image, flavor, PCI alias and project of the stored qualification are the Hub's and the
    provider's business; the guest gets none of them.
    """
    return {"driver_version": gpu["driver_version"], "device_count": gpu["device_count"]}


def render_user_data(guest: dict, spec: dict) -> str:
    """One JSON document for the carrier's PID 1. No cloud-config, no code, no shell."""
    binding = spec["oci_root"]
    # The v1 guest rejects unknown keys. Unmarked pins must receive exactly the old shape.
    stop_signal = spec.get("stop_signal") if binding.get("carrier", {}).get(STOP_SIGNAL_FEATURE) == "true" else None
    document = {
        "schema": BOOTSTRAP_SCHEMA,
        "contract": binding["contract"],
        "reserved_root": binding["reserved_root"],
        "spec": {
            **guest,
            **({"stop_signal": stop_signal} if stop_signal is not None else {}),
            **({"gpu": guest_gpu(guest["gpu"])} if guest.get("gpu") is not None else {}),
            "runtime_mode": OCI_ROOT,
            "name": spec["name"],
        },
    }
    return json.dumps(document, sort_keys=True, separators=(",", ":")) + "\n"
