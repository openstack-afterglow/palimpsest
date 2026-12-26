"""Initramfs staging for the generic Hub `oci-root` carrier.

The carrier is generic and credential-free: one image per kernel version, reused by every
instance. This module is the portable half of its builder:

1. it takes a prepared runtime tree (kernel modules, Python, BusyBox, the partition and ext4 tools,
   the SSH server, the CA bundle) and a pin manifest that names every file of that tree with
   size, SHA-256 and mode;
2. it refuses a tree with any path the manifest does not pin, any pinned path that is absent or
   different, any missing required tool, credential-like path names, and files carrying a
   private-key marker (a backstop scan, not proof that no credential is present);
3. it adds `/init` and the guest modules from this source tree, writes a deterministic initramfs
   with the reviewed `nova_boot_carrier` archive writer, and returns the carrier manifest.

The Linux half is `hub_instance_carrier_build`: it prepares the runtime tree from digest-pinned
Ubuntu packages and writes the partitioned disk with the kernel, GRUB and the `PAL-STATE`
filesystem. A carrier built this way has booted only in local QEMU emulation; none is qualified
for a cloud, and which inputs a qualified carrier pins remains an owner decision.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from pathlib import Path

from . import hub_instance_root as guest
from . import nova_boot_carrier as archive

PINS_SCHEMA = "palimpsest.instance.oci-root.carrier-inputs.v1"
MANIFEST_SCHEMA = "palimpsest.instance.oci-root.carrier-manifest.v1"
GUEST_MODULES = ("hub_instance_root.py", "hub_instance_ssh.py", "hub_instance_supervisor.py", "nova_ceph_boot.py")
INIT = "#!/bin/sh\nexec /usr/bin/python3 -I -B /bootstrap/hub_instance_root.py\n"
# The GPU carrier variant (`hub_instance_carrier_gpu`) stages one more module and starts there. The
# four modules above are the same files in both variants; the CPU carrier never contains this one.
GPU_GUEST_MODULES = (*GUEST_MODULES, "hub_instance_gpu.py")
GPU_INIT = "#!/bin/sh\nexec /usr/bin/python3 -I -B /bootstrap/hub_instance_gpu.py\n"
# Every helper the guest modules execute by path, plus what PID 1 reads. `pal/bin` holds the static
# tools that stay usable after the root switch, under the reserved directory's carrier view.
REQUIRED_FILES = (
    "bin/sh",  # The interpreter of `/init` and of the DHCP callback.
    "usr/bin/python3",
    "bin/busybox",
    "sbin/modprobe",
    "sbin/blkid",  # `nova_ceph_boot._unique_label`: how PID 1 finds the state partition.
    "sbin/losetup",
    "sbin/sfdisk",
    "sbin/e2fsck",
    "sbin/resize2fs",
    "pal/bin/busybox",
    "pal/bin/dropbear",
    "pal/bin/dropbearkey",
    guest.CA_BUNDLE.lstrip("/"),
)
MODULE_INDEXES = ("modules.builtin", "modules.builtin.modinfo", "modules.dep", "modules.dep.bin")
# Paths the builder writes itself; a prepared tree must not bring its own.
BUILDER_PATHS = ("init", "bootstrap", "dev", "proc", "sys", "run", "newroot", guest.RESERVED_NAME)
MAX_PINS = 100000
MAX_SCAN = 4 * 1024 * 1024
_KERNEL = re.compile(r"[0-9][A-Za-z0-9.+~_-]{0,63}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_SECRET_MARKERS = (b"PRIVATE KEY-----", b"BEGIN OPENSSH PRIVATE KEY")
_SECRET_NAMES = re.compile(r"(^|/)(seed\.json|id_(rsa|ed25519|ecdsa)|[^/]*\.pem\.key|clouds\.ya?ml)$")

CarrierError = archive.CarrierError


def resolve_pinned(pins: dict, path: str) -> str | None:
    """The pinned regular file a path names inside the initramfs, following pinned symlinks.

    Lexical only: a target is relative to the link's directory or, when absolute, to the root of
    the tree. A target outside the tree, a loop or a symlinked parent directory resolves to None.
    """
    for _ in range(8):
        if path in pins["files"]:
            return path
        target = pins["symlinks"].get(path)
        if target is None:
            return None
        parts = [] if target.startswith("/") else path.split("/")[:-1]
        for part in target.split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if not parts:
                    return None
                parts.pop()
            else:
                parts.append(part)
        path = "/".join(parts)
    return None


def validate_pins(pins) -> dict:
    """The complete inventory of a prepared runtime tree. Nothing outside it is staged."""
    if not isinstance(pins, dict) or set(pins) != {"schema", "kernel_release", "files", "symlinks"}:
        raise CarrierError("carrier pins: fields")
    if pins["schema"] != PINS_SCHEMA:
        raise CarrierError("carrier pins: schema")
    if not isinstance(pins["kernel_release"], str) or not _KERNEL.fullmatch(pins["kernel_release"]):
        raise CarrierError("carrier pins: kernel release")
    files, links = pins["files"], pins["symlinks"]
    if not isinstance(files, dict) or not isinstance(links, dict) or not 1 <= len(files) + len(links) <= MAX_PINS:
        raise CarrierError("carrier pins: inventory")
    if set(files) & set(links):
        raise CarrierError("carrier pins: path pinned twice")
    for path in (*files, *links):
        archive.archive_path(path)
        if path.split("/", 1)[0] in BUILDER_PATHS:
            raise CarrierError("carrier pins: builder-owned path " + path)
        if _SECRET_NAMES.search(path):
            raise CarrierError("carrier pins: credential-like path " + path)
    for path, record in files.items():
        if (
            not isinstance(record, dict)
            or set(record) != {"sha256", "size", "mode"}
            or not isinstance(record["sha256"], str)
            or not _SHA256.fullmatch(record["sha256"])
            or type(record["size"]) is not int
            or not 0 <= record["size"] <= archive.MAX_FILE_BYTES
            or type(record["mode"]) is not int
            or record["mode"] & ~0o755  # No setuid/setgid/sticky and nothing group- or world-writable.
        ):
            raise CarrierError("carrier pins: file record " + path)
    for path, target in links.items():
        if not isinstance(target, str) or not target.isascii() or not 0 < len(target) <= 1024 or "\0" in target:
            raise CarrierError("carrier pins: symlink " + path)
    for required in REQUIRED_FILES:
        if required not in files and required not in links:
            raise CarrierError("carrier pins: required file missing " + required)
        resolved = resolve_pinned(pins, required)
        if resolved is None:
            raise CarrierError("carrier pins: required file does not resolve " + required)
        if required != guest.CA_BUNDLE.lstrip("/") and files[resolved]["mode"] & 0o111 != 0o111:
            raise CarrierError("carrier pins: required file is not executable " + required)
    for index in MODULE_INDEXES:
        if "lib/modules/" + pins["kernel_release"] + "/" + index not in files:
            raise CarrierError("carrier pins: module index missing " + index)
    return pins


def _refuse_secret(path: Path, relative: str) -> None:
    """A backstop, not a proof: it catches PEM/OpenSSH private-key markers in the first 4 MiB.

    That the carrier holds no credential follows from its inputs (public distribution packages
    named in the lock, and this repository's guest modules), not from this scan.
    """
    with archive._open_source(path) as stream:
        head = stream.read(MAX_SCAN)
    if any(marker in head for marker in _SECRET_MARKERS):
        raise CarrierError("carrier input contains private key material: " + relative)


def verify_tree(tree: Path, pins: dict) -> None:
    """The tree equals the pinned inventory exactly: no extra, missing, changed or special entry."""
    seen_files, seen_links = set(), set()
    for path in sorted(tree.rglob("*")):
        relative = path.relative_to(tree).as_posix()
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if stat.S_ISLNK(info.st_mode):
            if pins["symlinks"].get(relative) != os.readlink(path):
                raise CarrierError("carrier input not pinned: " + relative)
            seen_links.add(relative)
        elif stat.S_ISREG(info.st_mode):
            record = pins["files"].get(relative)
            if record is None or archive.file_identity(path) != record:
                raise CarrierError("carrier input not pinned: " + relative)
            _refuse_secret(path, relative)
            seen_files.add(relative)
        else:
            raise CarrierError("carrier input is a special file: " + relative)
    if seen_files != set(pins["files"]) or seen_links != set(pins["symlinks"]):
        raise CarrierError("carrier input missing a pinned path")


def stage(
    tree: Path, pins: dict, root: Path, sources: Path | None = None, *, modules=GUEST_MODULES, init: str = INIT
) -> dict:
    """Copy the verified tree into a new `root` and add `/init` and the guest modules.

    `modules` and `init` are the CPU carrier's unless the GPU variant names its own pair.
    """
    if (tuple(modules), init) not in ((GUEST_MODULES, INIT), (GPU_GUEST_MODULES, GPU_INIT)):
        raise CarrierError("carrier variant: unknown guest modules or init")
    wanted = tuple(modules)
    validate_pins(pins)
    verify_tree(tree, pins)
    sources = sources if sources is not None else Path(__file__).resolve().parent
    root.mkdir()
    for path in sorted(tree.rglob("*")):
        relative = path.relative_to(tree)
        target = root / relative
        if path.is_symlink():
            target.symlink_to(os.readlink(path))
        elif path.is_dir():
            target.mkdir()
        else:
            shutil.copyfile(path, target, follow_symlinks=False)
            os.chmod(target, pins["files"][relative.as_posix()]["mode"])
    # The copy is verified again: what is archived is what was pinned.
    verify_tree(root, pins)
    for name in ("bootstrap", "dev", "proc", "sys", "run", "newroot", guest.RESERVED_NAME):
        (root / name).mkdir()
    modules = {}
    for name in wanted:
        target = root / "bootstrap" / name
        shutil.copyfile(sources / name, target, follow_symlinks=False)
        os.chmod(target, 0o644)
        modules[name] = archive.file_identity(target)
    (root / "init").write_text(init)
    os.chmod(root / "init", 0o755)
    # Directory modes are fixed here, not inherited from the builder's umask: the archive is the
    # same wherever it is built.
    for path in (root, *root.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            os.chmod(path, 0o755)
    return modules


def build_initramfs(
    tree: Path,
    pins: dict,
    work: Path,
    target: Path,
    sources: Path | None = None,
    *,
    modules=GUEST_MODULES,
    init: str = INIT,
) -> dict:
    """Write the initramfs and return the carrier manifest. `work` and `target` must not exist."""
    modules = stage(tree, pins, work, sources, modules=modules, init=init)
    archive.write_initramfs(work, target)
    inputs = "sha256:" + hashlib.sha256(archive.canonical_json(pins)).hexdigest()
    return {
        "schema": MANIFEST_SCHEMA,
        "contract": guest.CARRIER_CONTRACT,
        "kernel_release": pins["kernel_release"],
        "inputs_digest": inputs,
        "guest_modules": modules,
        "initramfs": archive.file_identity(target),
    }
