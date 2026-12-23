#!/usr/bin/env python3
"""Boot the oci-root carrier locally in QEMU full emulation (TCG) and record what the guest did.

    hub/.venv/bin/python scripts/run_oci_root_carrier_tcg.py --carrier <dir with disk.raw> [--cases a,b]

For each case this prepares, on the host: small real images (alpine:3.20 and ubuntu:24.04 plus
layers of their own) converted layer by layer to SquashFS with the Hub packer's fixed arguments; a
throwaway CA, server certificate and SSH key pair; and the Nova user data rendered by the Hub's own
`instance_oci_root.render_user_data`. It then runs `oci_root_carrier_tcg_driver.py` in a container
without outside network and collects console logs, service logs and `summary.json`.

This is emulation on this machine, not KVM and not OpenStack: timings and memory are indicative,
and nothing here qualifies a carrier for a cloud. Private keys of a run are deleted afterwards.
"""

from __future__ import annotations

import argparse
import datetime
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
import uuid
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(REPOSITORY / "src"), str(REPOSITORY / "hub/src")]

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec, ed25519  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from palimpsest_hub.services import instance_oci_root  # noqa: E402

from palimpsest_local import hub_instance_gpu as guest_gpu  # noqa: E402
from palimpsest_local import hub_instance_root as guest_init  # noqa: E402
from palimpsest_local.oci_packer import SQUASHFS_PACKER_FIXED_ARGUMENTS  # noqa: E402

CACHE = Path(os.environ.get("PALIMPSEST_OCI_ROOT_CACHE", Path.home() / ".cache/palimpsest-oci-root"))
DOCKER = os.environ.get("PALIMPSEST_DOCKER", shutil.which("docker") or "/opt/homebrew/bin/docker")
HARNESS_IMAGE = "pal-ocir-harness:local"
HARNESS_DOCKERFILE = """FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \\
    qemu-system-x86 dnsmasq-base iproute2 python3 openssh-client squashfs-tools && rm -rf /var/lib/apt/lists/*
"""
HUB_NAME = "hub.palimpsest.test"
WORKLOAD = """#!/bin/sh
# Test workload of the oci-root carrier boot test. It runs as a child of PID 1 in the composed root.
echo "workload: pid $$ in $(grep ^PRETTY_NAME= /etc/os-release)"
echo $$ > /srv/app/pid
echo boot >> /srv/app/boots
n=0
touch /run/workload-ready
while :; do
  [ -e /from-ssh ] && cp /from-ssh /srv/app/seen-from-ssh
  date +%s > /srv/app/heartbeat
  ( ( sleep 1 ) & )
  n=$((n+1)); echo $n > /srv/app/orphans
  sleep 2
done
"""
IMAGES = {
    "alpine": {"base": "alpine:3.20", "extra": ""},
    "ubuntu": {"base": "ubuntu:24.04", "extra": ""},
    "alpine-baduser": {"base": "alpine:3.20", "extra": "USER nosuchuser\n"},
    # Root's shell is changed to a path that does not exist: the image has no usable shell for SSH.
    "alpine-noshell": {
        "base": "alpine:3.20",
        "extra": "RUN sed -i 's#^root:\\(.*\\):/bin/[a-z]*$#root:\\1:/bin/nope#' /etc/passwd\n",
    },
    # The official image as it is: its own entrypoint and command, logs linked to /dev/stdout and
    # /dev/stderr. Only the two marker layers are added.
    "nginx": {"base": "nginx:1.27-alpine", "extra": "", "own_command": True},
}
FAILURE = {"scenario": "failure", "image": "alpine", "os_id": "alpine"}
CASES = {
    "alpine-lifecycle": {"scenario": "lifecycle", "image": "alpine", "os_id": "alpine", "restart": True},
    "ubuntu-ready": {
        "scenario": "ready-only",
        "image": "ubuntu",
        "os_id": "ubuntu",
        "memory_mib": 1024,
        "probe": "echo bash=$BASH_VERSION; bash -c 'echo bash-ok'; dpkg-query -W -f='${Version}\\n' base-files; apt-get --version | head -1",
        "probe_expect": "bash-ok",
    },
    "alpine-scsi": {
        "scenario": "ready-only",
        "image": "alpine",
        "os_id": "alpine",
        "bus": "virtio-scsi",
        "probe": "ls /sys/block; grep ' /.palimpsest/state ' /proc/mounts",
        # The state partition is the last one: 2 on the CPU carrier, 3 after the GPU carrier's driver partition.
        "probe_expect": "/dev/sda{state_partition}",
    },
    "corrupt-layer": {
        **FAILURE,
        "corrupt_index": 1,
        "expect_stage": "layers",
        "expect_code": "layer_digest_mismatch",
        "expect_report": True,
        "expect_again": "first_boot_failed",
    },
    "hub-unresolvable": {
        **FAILURE,
        "origin": "https://nohub.palimpsest.test:8443",
        # Review R2: the lookup is retried until the capability expires, so the expiry is near.
        "expires_in": 150,
        "expect_retry": "origin",
        "expect_stage": "metadata",
        "expect_code": "origin_unresolved",
        "expect_report": False,
        # The error result was sealed and could not be sent: the next boot does not try again.
        "expect_again": "first_boot_failed",
    },
    "hub-refused": {
        **FAILURE,
        "origin": f"https://{HUB_NAME}:8444",
        "expires_in": 150,
        "expect_retry": "layers",
        "expect_stage": "layers",
        "expect_code": "layer_download_unavailable",
        "expect_report": False,
        "expect_again": "first_boot_failed",
    },
    "bad-user": {
        **FAILURE,
        "image": "alpine-baduser",
        "after_switch": True,
        "expect_stage": "supervisor",
        "expect_code": "invalid_runtime_identity",
        "expect_report": True,
        "expect_again": "first_boot_failed",
    },
    "early-exit": {"scenario": "early-exit", "image": "alpine", "os_id": "alpine"},
    "lost-report-same-boot": {
        "scenario": "lost-report",
        "image": "alpine",
        "os_id": "alpine",
        "refuse_results": 4,
        "mode": "same-boot",
    },
    "lost-report-reboot": {
        "scenario": "lost-report",
        "image": "alpine",
        "os_id": "alpine",
        "mode": "reboot",
    },
    "no-shell": {
        "scenario": "no-ssh",
        "image": "alpine-noshell",
        "os_id": "alpine",
        "expect_reason": "image_has_no_usable_shell",
    },
    # Review N1: no DHCP answer for the first 40 s (longer than one udhcpc run) and a metadata
    # service that answers 503 for 25 s after its first request.
    "slow-metadata": {
        "scenario": "slow-network",
        "image": "alpine",
        "os_id": "alpine",
        "dhcp_delay_seconds": 40,
        "metadata_503_seconds": 25,
    },
    # Review N5: the Hub serves the layers, then accepts every PUT and never answers.
    "unresponsive-hub": {
        "scenario": "silent-hub",
        "image": "alpine",
        "os_id": "alpine",
        "restart": True,
        "stall_puts": True,
    },
    # Review N6: the Hub stored the result, its 204 was lost, the next attempt comes after the expiry.
    "lost-report-expired": {
        "scenario": "lost-report",
        "image": "alpine",
        "os_id": "alpine",
        "mode": "reboot",
        "expires_in": 240,
        "wait_for_expiry": True,
    },
    # Review N3: the official nginx image logs through /dev/stdout and /dev/stderr.
    "nginx-stdout": {
        "scenario": "dev-stdout",
        "image": "nginx",
        "os_id": "alpine",
        "readiness": ["/bin/sh", "-c", "wget -q -O /dev/null http://127.0.0.1/"],
        "probe": "wget -q -O - http://127.0.0.1/ | grep -i '<title>'; wget -q -O /dev/null http://127.0.0.1/from-the-harness || true; sleep 2",
        "probe_expect": "Welcome to nginx",
        "expect_log": ["GET /from-the-harness HTTP/1.1", "start worker process"],
    },
    # ...and a command that runs as another user opens the same names (it must own its pipes).
    "stdout-as-user": {
        "scenario": "dev-stdout",
        "image": "alpine",
        "os_id": "alpine",
        "user": "nobody",
        "command": [
            "/bin/sh",
            "-c",
            "echo to-stdout-as-$(id -u) > /dev/stdout; echo to-stderr > /dev/stderr; "
            "ls /dev/fd/ > /dev/null && echo fd-listed; echo piped | cat /dev/stdin; "
            "touch /tmp/ready; exec sleep 100000",
        ],
        "readiness": ["/bin/sh", "-c", "test -e /tmp/ready"],
        "probe": "true",
        "probe_expect": "",
        "expect_log": ["to-stdout-as-65534", "to-stderr", "fd-listed", "piped"],
    },
    # Review R2: on the reboot the lease comes without a name service. Acknowledged result and a
    # restart policy: the workload runs, restart reports wait for the name.
    "dns-outage-reboot": {"scenario": "dns-outage", "image": "alpine", "os_id": "alpine", "restart": True},
    # ...and with the first result still pending: the workload runs first, the replay follows.
    "dns-outage-reboot-pending": {"scenario": "dns-outage", "image": "alpine", "os_id": "alpine", "pending": True},
    # Review R1: the Hub acknowledges while the boot volume is full, and the instance reboots full.
    "full-state-disk": {
        "scenario": "full-disk",
        "image": "alpine",
        "os_id": "alpine",
        "refuse_results": 1000000,
        "volume_gib": 3,
        # A command that writes nothing after it started: on a full volume a workload that keeps
        # rewriting a file frees and takes a block all the time, which PID 1's write could catch.
        "command": [
            "/bin/sh",
            "-c",
            "echo $$ > /srv/app/pid; echo boot >> /srv/app/boots; touch /run/workload-ready; exec sleep 100000",
        ],
    },
    # Review R3: the power button during a metadata outage on a reboot.
    "power-button-metadata-outage": {"scenario": "power-during-outage", "image": "alpine", "os_id": "alpine"},
    # Review S1: Nova lists another key on the reboot; the user added one of their own before.
    "ssh-key-rotation": {"scenario": "key-rotation", "image": "alpine", "os_id": "alpine"},
    # ...and the boot volume is full at that reboot, so neither file of the change can be written anew.
    "ssh-key-rotation-full-disk": {
        "scenario": "key-rotation",
        "image": "alpine",
        "os_id": "alpine",
        "full": True,
        "volume_gib": 3,
        # As in `full-state-disk`: a command that writes nothing after it started.
        "command": [
            "/bin/sh",
            "-c",
            "echo $$ > /srv/app/pid; echo boot >> /srv/app/boots; touch /run/workload-ready; exec sleep 100000",
        ],
    },
}
# A spec that asks for a GPU. This emulation has no NVIDIA device, so the GPU carrier must refuse
# the boot after it verified and mounted its driver partition, ran the driver's tool and asked the
# kernel to load the module; the CPU carrier must refuse the spec itself. Neither may run the workload.
GPU_REFUSED_BY_CPU_CARRIER = {
    "expect_stage": "metadata",
    "expect_code": "spec_fields",
    "expect_report": False,
    "expect_again": "spec_fields",
}
CASES["gpu-requested"] = {
    **FAILURE,
    "gpu": {"device_count": 1},
    "variants": {
        "cpu": GPU_REFUSED_BY_CPU_CARRIER,
        "gpu": {
            "expect_stage": "gpu",
            "expect_code": "gpu_device_absent",
            "expect_report": True,
            "expect_again": "first_boot_failed",
            "expect_console": ["gpu-assets device=/dev/vda2", "verified=1", "gpu-module name=nvidia loaded=0 pci=0"],
            # The module must have been accepted by this kernel and then found no device.
            "expect_console_pattern": ["NVRM: No NVIDIA (GPU|devices) (found|probed)"],
            "forbid_console": [
                "module verification failed",
                "Unknown symbol",
                "disagrees about version",
                "gpu ready=1",
            ],
        },
    },
}
# The profile names another driver than the carrier ships: refused before anything is mounted or loaded.
CASES["gpu-wrong-driver"] = {
    **FAILURE,
    "gpu": {"device_count": 1, "driver_version": "535.999.99"},
    "variants": {
        "cpu": GPU_REFUSED_BY_CPU_CARRIER,
        "gpu": {
            "expect_stage": "gpu",
            "expect_code": "gpu_driver_version_mismatch",
            "expect_report": True,
            "expect_again": "first_boot_failed",
            "forbid_console": ["gpu-assets", "gpu-module", "NVRM"],
        },
    },
}
# No GPU is requested and none exists: an ordinary Ubuntu boot on the GPU carrier, in which root mounts
# the carrier's driver partition over SSH and uses it the way PID 1 exposes it on a GPU instance. This
# shows that the pinned kernel mounts the partition, that the driver's tool and NVML start with the
# image's own loader and C library, that the image's `ldconfig` then resolves the driver libraries
# while its C library stays its own, and that another user can read and run them. It is not PID 1's
# own exposure (`GpuRuntime.expose`), which needs a device to be reached, and it computes nothing.
GPU_USERSPACE_PROBE = r"""set -eu
mkdir -p /mnt/gpu /usr/local/nvidia
mount -t squashfs -o ro,nosuid,nodev /dev/vda2 /mnt/gpu
mount --bind /mnt/gpu/usr/local/nvidia /usr/local/nvidia
test "$(readlink /usr/local/nvidia/lib64)" = lib
test -f /mnt/gpu/lib/modules/$(uname -r)/kernel/{module_directory}/nvidia.ko
test -f /mnt/gpu/lib/modules/$(uname -r)/kernel/{module_directory}/nvidia-uvm.ko
! ls /usr/local/nvidia/lib | grep -v -E '^lib(cuda|cudadebugger|nvidia-[a-z0-9-]+)\.so' || exit 1
LD_LIBRARY_PATH=/usr/local/nvidia/lib /usr/local/nvidia/bin/nvidia-smi -h | head -1
echo /usr/local/nvidia/lib > /etc/ld.so.conf.d/zz-palimpsest-nvidia.conf
ldconfig
ldconfig -p | grep -F 'libcuda.so.1 ' | grep -F '=> /usr/local/nvidia/lib/libcuda.so.1'
ldconfig -p | grep -F 'libnvidia-ml.so.1 ' | grep -F '=> /usr/local/nvidia/lib/libnvidia-ml.so.1'
test "$(ldconfig -p | grep -c -F '/usr/local/nvidia/')" -ge 5
! ldconfig -p | grep -E '(libc|libm|libpthread|libdl|librt|ld-linux-x86-64)\.so' | grep -F /usr/local/nvidia || exit 1
ldconfig -p | grep -F 'libc.so.6 ' | grep -F '=> /lib/x86_64-linux-gnu/libc.so.6'
ln -s /usr/local/nvidia/bin/nvidia-smi /usr/local/bin/nvidia-smi
env -u LD_LIBRARY_PATH su -s /bin/sh nobody -c 'nvidia-smi -h | head -1; head -c 4 /usr/local/nvidia/lib/libcuda.so.1 | od -An -c'
touch /usr/local/nvidia/lib/written 2>/dev/null && exit 1
echo gpu-userspace-ok
"""
CASES["gpu-driver-userspace"] = {
    "scenario": "ready-only",
    "image": "ubuntu",
    "os_id": "ubuntu",
    "memory_mib": 1024,
    "only": "gpu",
    "probe": GPU_USERSPACE_PROBE,
    "probe_expect": "gpu-userspace-ok",
}
# The same boot, but the carrier's own guest code does the work: root runs the carrier's interpreter
# on `hub_instance_gpu` from the carrier view and calls what PID 1 calls on a GPU instance once a
# device was verified: the partition check, the mount, `GpuRuntime.expose` on the composed root,
# `refresh_library_cache`, and `make_nodes` in a scratch directory with made-up majors. Then the image
# is asked what it sees. It is still not PID 1's boot of a GPU instance: no device, no module, the
# root is already switched, and the device nodes are not the driver's.
GPU_EXPOSURE_PROBE = r"""set -eu
C=/.palimpsest/carrier
mkdir /tmp/pal-nodes
PYTHONHOME=$C/usr $C/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2 --library-path $C/usr/lib/x86_64-linux-gnu \
  $C/usr/bin/python3 -B - <<'PY'
import json, os, stat, sys
sys.path.insert(0, "/.palimpsest/carrier/bootstrap")
import hub_instance_gpu as gpu
guest, precedent = gpu.guest, gpu.precedent
lines = []
guest.console = lambda event, **fields: lines.append([event, fields])
runtime = gpu.GpuRuntime()
record = gpu.load_assets("/.palimpsest/carrier" + gpu.ASSETS_FILE)
state = [line.split()[0] for line in open("/proc/mounts") if line.split()[1] == guest.STATE][0]
device = gpu.assets_device(state, record["partition"])
gpu.verify_assets(device, record["assets"])
os.makedirs(gpu.MOUNT, exist_ok=True)
flags = precedent.MS_RDONLY | precedent.MS_NOSUID | precedent.MS_NODEV
runtime.syscalls.mount(device, gpu.MOUNT, "squashfs", flags)
precedent._mount_entry(gpu.MOUNT, "squashfs", ro=True)
runtime.expose("/")
cache = gpu.refresh_library_cache()
gpu.make_nodes(gpu.device_nodes(195, 511, [0]), "/tmp/pal-nodes")
nodes = {}
for name in sorted(os.listdir("/tmp/pal-nodes")):
    node = os.lstat("/tmp/pal-nodes/" + name)
    nodes[name] = [stat.S_ISCHR(node.st_mode), os.major(node.st_rdev), os.minor(node.st_rdev), stat.S_IMODE(node.st_mode)]
environment = gpu.workload_environment({"PATH": "/usr/bin"})
print("guest-code", json.dumps([device, lines, cache, nodes, environment], sort_keys=True))
PY
grep -E '^[^ ]+ /usr/local/nvidia squashfs ro,nosuid,nodev' /proc/mounts
test "$(readlink /usr/local/bin/nvidia-smi)" = /usr/local/nvidia/bin/nvidia-smi
test "$(cat /etc/ld.so.conf.d/zz-palimpsest-nvidia.conf)" = /usr/local/nvidia/lib
ldconfig -p | grep -F 'libcuda.so.1 ' | grep -F '=> /usr/local/nvidia/lib/libcuda.so.1'
ldconfig -p | grep -F 'libc.so.6 ' | grep -F '=> /lib/x86_64-linux-gnu/libc.so.6'
! ldconfig -p | grep -E '(libc|libm|libpthread|libdl|librt|ld-linux-x86-64)\.so' | grep -F /usr/local/nvidia || exit 1
test -z "${LD_LIBRARY_PATH:-}"
nvidia-smi -h | head -1
su -s /bin/sh nobody -c 'nvidia-smi -h | head -1; head -c 4 /usr/local/nvidia/lib/libcuda.so.1 | od -An -c'
touch /usr/local/nvidia/lib/written 2>/dev/null && exit 1
echo gpu-exposure-ok
"""
CASES["gpu-exposure-code"] = {
    "scenario": "ready-only",
    "image": "ubuntu",
    "os_id": "ubuntu",
    "memory_mib": 1024,
    "only": "gpu",
    "probe": GPU_EXPOSURE_PROBE,
    "probe_expect": "gpu-exposure-ok",
}
# Settings that shape the guest's input on the host and are not the driver's business.
HOST_ONLY = ("image", "origin", "restart", "corrupt_index", "command", "readiness", "user", "expires_in")
HOST_ONLY += ("gpu", "variants", "only")


def for_carrier(settings: dict, manifest: dict) -> dict | None:
    """A case as it applies to this carrier variant: its expectations and its partition numbers.

    None: the case is about the other variant only and is not run on this carrier.
    """
    variant = "gpu" if "gpu" in manifest else "cpu"
    if settings.get("only", variant) != variant:
        return None
    chosen = {**settings, **settings.get("variants", {}).get(variant, {})}
    if "gpu" in chosen:
        # The Hub's stored qualification; its renderer passes on the driver version and the count only.
        driver = manifest["gpu"]["driver_version"] if variant == "gpu" else "535.309.01"
        chosen["gpu"] = {
            "image_id": str(uuid.uuid4()),
            "flavor_id": "tcg-gpu",
            "pci_alias": "tcg:1",
            "project_id": uuid.uuid4().hex,
            "base_image": {},
            "driver_version": driver,
            **chosen["gpu"],
        }
    if isinstance(chosen.get("probe_expect"), str):
        chosen["probe_expect"] = chosen["probe_expect"].replace("{state_partition}", "3" if variant == "gpu" else "2")
    if variant == "gpu" and isinstance(chosen.get("probe"), str):
        chosen["probe"] = chosen["probe"].replace("{module_directory}", manifest["gpu"]["module_directory"])
    return chosen


def docker(*arguments: str, capture: bool = False, data: bytes | None = None, check: bool = True) -> str:
    done = subprocess.run([DOCKER, *arguments], check=False, input=data, stdout=subprocess.PIPE if capture else None)
    if check and done.returncode:
        raise SystemExit(f"docker {arguments[0]} failed with status {done.returncode}")
    return (done.stdout or b"").decode()


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def limits(args) -> list[str]:
    return ["--cpus", str(args.cpus), "--memory", args.memory]


def ensure_harness() -> None:
    if not docker("images", "-q", HARNESS_IMAGE, capture=True).strip():
        docker("build", "-q", "-t", HARNESS_IMAGE, "-", data=HARNESS_DOCKERFILE.encode())


def read_fixture(name: str, target: Path) -> dict:
    """Re-use explicitly selected local immutable SquashFS fixtures without any registry calls."""
    record = json.loads((target / "image.json").read_text())
    if record["name"] != name or record["platform"] != "linux/amd64" or not record["layers"]:
        raise SystemExit(f"{name}: invalid local fixture record")
    for layer in record["layers"]:
        digest = layer["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise SystemExit(f"{name}: invalid local fixture digest")
        path = target / "layers" / f"{digest[7:]}.squashfs"
        if path.stat().st_size != layer["size_bytes"] or sha256(path) != digest[7:]:
            raise SystemExit(f"{name}: fixture differs from its record ({path.name})")
    return record


def prepare_image(args, name: str, target: Path) -> dict:
    """Build a small multi-layer linux/amd64 image and convert each OCI layer to SquashFS."""
    record_path = target / "image.json"
    if record_path.exists():
        return read_fixture(name, target)
    definition = IMAGES[name]
    context = target / "context"
    context.mkdir(parents=True)
    (context / "layer2-marker").write_text(f"layer2 of the {name} test image\n")
    (context / "layer3-marker").write_text(f"layer3 of the {name} test image\n")
    (context / "workload.sh").write_text(WORKLOAD)
    os.chmod(context / "workload.sh", 0o755)
    base_digest = json.loads(
        docker("buildx", "imagetools", "inspect", definition["base"], "--format", "{{json .Manifest}}", capture=True)
    )["digest"]
    base = definition["base"].split(":")[0] + "@" + base_digest
    own = "" if definition.get("own_command") else 'WORKDIR /srv/app\nCMD ["/bin/sh", "/srv/app/workload.sh"]\n'
    (context / "Dockerfile").write_text(
        f"FROM {base}\nCOPY layer2-marker /srv/app/layer2-marker\n"
        f"COPY layer3-marker workload.sh /srv/app/\n{definition['extra']}"
        f"ENV PAL_TEST=1\n{own}"
    )
    tag = f"pal-ocir-test-{name}:{uuid.uuid4().hex}"
    docker("build", "-q", "--platform", "linux/amd64", "--provenance=false", "-t", tag, str(context))
    try:
        docker("save", "-o", str(target / "image.tar"), tag)
    finally:
        docker("rmi", tag, capture=True)
    blobs = target / "blobs"
    with tarfile.open(target / "image.tar") as archive:
        archive.extractall(blobs, filter="data")

    def blob(digest: str) -> Path:
        return blobs / "blobs" / digest.replace(":", "/")

    manifest = json.loads((blobs / "index.json").read_text())["manifests"][0]
    document = json.loads(blob(manifest["digest"]).read_text())
    while "manifests" in document:  # An index of platforms: take linux/amd64.
        chosen = next(m for m in document["manifests"] if m.get("platform", {}).get("architecture") == "amd64")
        document = json.loads(blob(chosen["digest"]).read_text())
    config = json.loads(blob(document["config"]["digest"]).read_text())
    sources = target / "tar"
    sources.mkdir()
    for index, layer in enumerate(document["layers"]):
        shutil.copyfile(blob(layer["digest"]), sources / f"{index}.tar")
        with tarfile.open(sources / f"{index}.tar") as archive:  # Transparent gzip.
            if any(Path(member.name).name.startswith(".wh.") for member in archive):
                raise SystemExit(f"{name}: layer {index} has whiteouts; this harness does not convert them")
    (target / "layers").mkdir()
    script = "set -eu\nfor f in /in/*.tar; do n=$(basename $f .tar); "
    script += "if [ \"$(head -c2 $f | od -An -tx1 | tr -d ' ')\" = 1f8b ]; then gzip -dc $f; else cat $f; fi | "
    script += f"mksquashfs - /out/$n.squashfs {' '.join(SQUASHFS_PACKER_FIXED_ARGUMENTS)} >/dev/null; done\nmksquashfs -version | head -1\n"
    packer = docker(
        "run", "--rm", "--network", "none", *limits(args), "-v", f"{sources}:/in:ro", "-v", f"{target / 'layers'}:/out",
        HARNESS_IMAGE, "sh", "-c", script, capture=True,
    )  # fmt: skip
    layers = []
    for index, layer in enumerate(document["layers"]):
        path = target / "layers" / f"{index}.squashfs"
        digest = sha256(path)
        path.rename(target / "layers" / f"{digest}.squashfs")
        layers.append(
            {
                "oci_layer": layer["digest"],
                "digest": "sha256:" + digest,
                "size_bytes": (target / "layers" / f"{digest}.squashfs").stat().st_size,
            }
        )
    record = {
        "name": name, "base": definition["base"], "base_digest": base_digest, "platform": "linux/amd64",
        "layers": layers, "config": config["config"], "packer": packer.strip(),
        "packer_arguments": list(SQUASHFS_PACKER_FIXED_ARGUMENTS),
    }  # fmt: skip
    record_path.write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    for leftover in ("image.tar", "blobs", "tar", "context"):
        path = target / leftover
        shutil.rmtree(path) if path.is_dir() else path.unlink()
    return record


def throwaway_tls(directory: Path) -> str:
    """A CA and a Hub server certificate that exist for this run only."""
    directory.mkdir()
    now = datetime.datetime.now(datetime.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name(
        [x509.NameAttribute(NameOID.COMMON_NAME, "palimpsest oci-root tcg throwaway CA " + secrets.token_hex(4))]
    )
    authority = (
        x509.CertificateBuilder().subject_name(ca_name).issuer_name(ca_name).public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=10))
        .not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, key_cert_sign=True, crl_sign=True, content_commitment=False, key_encipherment=False, data_encipherment=False, key_agreement=False, encipher_only=False, decipher_only=False), critical=True)
        .sign(ca_key, hashes.SHA256())
    )  # fmt: skip
    key = ec.generate_private_key(ec.SECP256R1())
    names = [x509.DNSName(HUB_NAME), x509.IPAddress(ipaddress.ip_address("10.77.0.1"))]
    server = (
        x509.CertificateBuilder().subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, HUB_NAME)]))
        .issuer_name(ca_name).public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=10)).not_valid_after(now + datetime.timedelta(days=2))
        .add_extension(x509.SubjectAlternativeName(names), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )  # fmt: skip
    pem = serialization.Encoding.PEM
    (directory / "server.pem").write_bytes(server.public_bytes(pem))
    (directory / "server.key").write_bytes(
        key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    (directory / "ca.pem").write_bytes(authority.public_bytes(pem))
    return authority.public_bytes(pem).decode()  # The CA key is never written.


def throwaway_ssh(directory: Path) -> str:
    directory.mkdir()
    key = ed25519.Ed25519PrivateKey.generate()
    (directory / "id_ed25519").write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, serialization.NoEncryption())
    )
    os.chmod(directory / "id_ed25519", 0o600)
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH).decode()
    (directory / "id_ed25519.pub").write_text(public + "\n")
    return public


def prepare_case(name: str, settings: dict, image: dict, images: Path, case: Path) -> None:
    case.mkdir(mode=0o700, parents=True)
    certificate = throwaway_tls(case / "tls")
    public_key = throwaway_ssh(case / "ssh")
    instance = str(uuid.uuid4())
    layers = [{"digest": layer["digest"], "size_bytes": layer["size_bytes"]} for layer in image["layers"]]
    (case / "layers").mkdir()
    for layer in layers:
        hexadecimal = layer["digest"].split(":")[1]
        shutil.copyfile(
            images / image["name"] / "layers" / f"{hexadecimal}.squashfs", case / "layers" / f"{hexadecimal}.squashfs"
        )
    config = image["config"]
    command = list(config.get("Entrypoint") or []) + list(config.get("Cmd") or [])
    guest = {
        "instance_id": instance,
        "origin": settings.get("origin", f"https://{HUB_NAME}:8443"),
        "capability": secrets.token_urlsafe(32),
        "expires_at": int(time.time()) + settings.get("expires_in", 3600),
        "layers": layers,
        "mode": "oci-chroot",
        "runtime": {
            "entrypoint": list(config.get("Entrypoint") or []),
            "cmd": list(config.get("Cmd") or []),
            "env": list(config.get("Env") or []),
            "working_dir": config.get("WorkingDir") or "",
            "user": config.get("User") or "",
        },
        "writable_bytes": 1024**3,
        "command": command,
        "readiness_argv": ["/bin/sh", "-c", "test -e /run/workload-ready"],
        "ca_certificates": [certificate],
        **(
            {"restart": {"policy": "unless-stopped", "capability": secrets.token_urlsafe(32)}}
            if settings.get("restart")
            else {}
        ),
    }
    if settings["scenario"] == "early-exit":
        guest["command"] = [
            "/bin/sh",
            "-ec",
            "echo $$ > /run/early-pid; while [ ! -e /run/probe-started ]; do sleep .1; done; exit 23",
        ]
        guest["readiness_argv"] = [
            "/bin/sh",
            "-ec",
            "test -s /run/early-pid; p=$(cat /run/early-pid); touch /run/probe-started; while kill -0 $p 2>/dev/null; do sleep .1; done; touch /run/probe-succeeded",
        ]
    if "command" in settings:
        guest["command"] = list(settings["command"])
    if "readiness" in settings:
        guest["readiness_argv"] = list(settings["readiness"])
    if "user" in settings:
        guest["runtime"]["user"] = settings["user"]
    if "gpu" in settings:
        guest["gpu"] = dict(settings["gpu"])
    spec = {
        "name": "tcg-" + name,
        "oci_root": {"contract": instance_oci_root.CARRIER_CONTRACT, "reserved_root": instance_oci_root.RESERVED_ROOT},
    }
    # The Hub's own renderer, and the guest's own validator on the result.
    user_data = instance_oci_root.render_user_data(guest, spec)
    if "gpu" in guest:
        # Only the GPU carrier's PID 1 knows the key; the CPU carrier's validator must refuse it.
        try:
            guest_init.validate_bootstrap(json.loads(user_data))
            raise SystemExit("the CPU carrier's validator accepted a GPU request")
        except guest_init.BootError:
            pass
        guest_gpu.install()
    try:
        guest_init.validate_bootstrap(json.loads(user_data))
    finally:
        guest_gpu.uninstall()
    (case / "user_data").write_text(user_data)
    meta = {
        "uuid": str(uuid.uuid4()),
        "hostname": f"tcg-{name}.novalocal",
        "name": "tcg-" + name,
        "meta": {"palimpsest_instance_id": instance},
        "public_keys": {"tcg-run": public_key + " throwaway@tcg-run"},
    }
    (case / "meta_data.json").write_text(json.dumps(meta))
    if settings["scenario"] == "key-rotation":
        # What the metadata service says from the second boot on: one other key, and not the first.
        # `ssh-user` is a key the user adds to authorized_keys over SSH; Nova never lists it.
        rotated = {**meta, "public_keys": {"tcg-run-next": throwaway_ssh(case / "ssh-next") + " next@tcg-run"}}
        (case / "meta_data.next.json").write_text(json.dumps(rotated))
        throwaway_ssh(case / "ssh-user")
    driver = {key: value for key, value in settings.items() if key not in HOST_ONLY}
    if "corrupt_index" in settings:
        driver["corrupt_layer"] = layers[settings["corrupt_index"]]["digest"]
    driver["image"] = {key: image[key] for key in ("name", "base", "base_digest", "layers")}
    (case / "case.json").write_text(json.dumps(driver, indent=1, sort_keys=True) + "\n")


def run_case(args, case: Path) -> bool:
    driver = REPOSITORY / "scripts" / "oci_root_carrier_tcg_driver.py"
    done = subprocess.run(
        [DOCKER, "run", "--rm", "--name", "pal-ocir-tcg-" + uuid.uuid4().hex, "--network", "none"]
        + ["--cap-add", "NET_ADMIN", "--device", "/dev/net/tun", *limits(args)]
        + ["-v", f"{case}:/case", "-v", f"{args.carrier.resolve()}:/carrier:ro", "-v", f"{driver}:/harness.py:ro"]
        + [HARNESS_IMAGE, "python3", "/harness.py", "--case", "/case", "--carrier", "/carrier"],
        check=False,
    )
    summary = case / "summary.json"
    return done.returncode == 0 and summary.exists() and json.loads(summary.read_text())["passed"] is True


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--carrier", type=Path, required=True, help="directory with disk.raw and manifest.json")
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--fixtures", type=Path, help="local directory with image.json and layers/ for each image")
    parser.add_argument("--cases", default=",".join(CASES))
    parser.add_argument("--cpus", type=float, default=3)
    parser.add_argument("--memory", default="3g")
    args = parser.parse_args()
    chosen = [name for name in args.cases.split(",") if name]
    if set(chosen) - set(CASES):
        raise SystemExit("unknown case: " + ", ".join(sorted(set(chosen) - set(CASES))))
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / "tcg.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another OCI-root TCG run holds the local lock") from None
        return run_suite(args, chosen)


def run_suite(args, chosen: list[str]) -> int:
    stamp = datetime.datetime.now(datetime.UTC).strftime("%Y%m%dT%H%M%SZ")
    evidence = (args.evidence or CACHE / "evidence" / stamp).resolve()
    evidence.mkdir(parents=True, exist_ok=True)
    ensure_harness()
    manifest = json.loads((args.carrier / "manifest.json").read_text())
    results = {}
    images = args.fixtures.resolve() if args.fixtures else evidence / "images"
    if args.fixtures:
        if images == (evidence / "images").resolve():
            raise SystemExit("local fixtures must be outside the evidence images directory")
        for image_name in sorted({CASES[name]["image"] for name in chosen}):
            record = read_fixture(image_name, images / image_name)
            target = evidence / "images" / image_name
            target.mkdir(parents=True, exist_ok=True)
            (target / "image.json").write_text(json.dumps(record, indent=1, sort_keys=True) + "\n")
    for name in chosen:
        settings = for_carrier(CASES[name], manifest)
        if settings is None:
            print(f"=== {name} === not run: it applies to the other carrier variant only", flush=True)
            continue
        image_name = settings["image"]
        if args.fixtures:
            image = read_fixture(image_name, images / image_name)
        else:
            image = prepare_image(args, image_name, images / image_name)
        case = evidence / name
        if case.exists():
            raise SystemExit(f"{case} exists; use a new --evidence directory")
        try:
            prepare_case(name, settings, image, images, case)
            print(f"=== {name} ===", flush=True)
            results[name] = run_case(args, case)
        finally:
            # The private inputs of the isolated fake services are not needed for evidence.
            for leftover in (
                "tls/server.key",
                "ssh/id_ed25519",
                "ssh-next/id_ed25519",
                "ssh-user/id_ed25519",
                "user_data",
            ):
                (case / leftover).unlink(missing_ok=True)
            shutil.rmtree(case / "layers", ignore_errors=True)
    document = {
        "carrier": {
            key: manifest[key]
            for key in ("kernel_release", "lock_digest", "disk", "initramfs", "guest_modules", "gpu")
            if key in manifest
        },
        "emulation": "QEMU x86_64 TCG full emulation in a local container; not KVM, not OpenStack",
        "cases": results,
        "not_applicable": sorted(name for name in chosen if name not in results),
    }
    (evidence / "summary.json").write_text(json.dumps(document, indent=1, sort_keys=True) + "\n")
    if not args.fixtures:
        for name in {CASES[name]["image"] for name in chosen}:
            shutil.rmtree(images / name / "layers", ignore_errors=True)
    print(json.dumps(results, indent=1), f"\nevidence: {evidence}")
    return 0 if results and all(results.values()) else 1


if __name__ == "__main__":
    raise SystemExit(main())
