"""Linux half of the Hub `oci-root` carrier builder: pinned packages -> runtime tree -> bootable disk.

`hub_instance_carrier` verifies a prepared runtime tree and writes the initramfs. This module
prepares that tree and the disk. It runs as root in a network-less `linux/amd64` container of the
digest-pinned Ubuntu 24.04 image, started by `scripts/build_oci_root_carrier.py`:

1. every input is a `.deb` named in `guest/oci-root-carrier/inputs.lock.json` with its SHA-256; the
   archive is verified before it is unpacked with `dpkg-deb -x` (no maintainer script runs);
2. the runtime tree gets only selected files: the kernel modules the guest loads and their
   dependencies, Python and its standard library, the static BusyBox, the partition and ext4
   tools, Dropbear, the shared libraries those ELF files name (resolved inside the pinned
   packages, never from the build container) and the CA bundle;
3. the disk is assembled without loop devices or mounts: `mke2fs -d` for the boot filesystem, an
   empty `PAL-STATE` ext4, an MBR written by `sfdisk`, and a GRUB BIOS core image with an embedded
   configuration placed in the gap before the first partition.

Nothing secret enters: the tree is checked by `hub_instance_carrier.verify_tree`, and the boot
filesystem holds only the kernel, the initramfs and the manifest. The same lock gives the same
bytes; `scripts/build_oci_root_carrier.py build --check-reproducible` builds twice and compares.

BIOS boot with an MBR only: no UEFI, and a boot volume above 2 TiB cannot be used in full.

A lock with `GPU_LOCK_SCHEMA` builds the GPU variant instead: the same steps on its own inputs, plus
what `hub_instance_carrier_gpu` adds (a read-only driver partition between the boot filesystem and
`PAL-STATE`, and one more guest module). Nothing of that is reachable from a CPU lock.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

from . import hub_instance_carrier as carrier
from . import hub_instance_root as guest
from . import nova_boot_carrier as archive

LOCK_SCHEMA = "palimpsest.instance.oci-root.carrier-lock.v1"
DISK_MANIFEST_SCHEMA = "palimpsest.instance.oci-root.carrier-disk.v1"
ROLES = ("builder", "runtime")
# The GPU variant's lock: the kernel and the NVIDIA driver built for exactly that kernel come from
# `driver_snapshot`, a second snapshot.ubuntu.com timestamp, because the archive no longer offers
# that pair at `snapshot`. Role `driver` is unpacked apart from the runtime packages.
GPU_LOCK_SCHEMA = "palimpsest.instance.oci-root.gpu-carrier-lock.v1"
GPU_ROLES = (*ROLES, "driver")
MULTIARCH = "usr/lib/x86_64-linux-gnu"
LOADER = MULTIARCH + "/ld-linux-x86-64.so.2"
PYTHON = "python3.12"
BOOT_LABEL = "PAL-BOOT"
SECTOR = 512
FIRST_SECTOR = 2048
BOOT_BYTES = 160 * 1024**2
STATE_BYTES = 64 * 1024**2
BOOT_UUID = "50414c2d-424f-4f54-8000-000000000001"
STATE_UUID = "50414c2d-5354-4154-8000-000000000002"
DISK_ID = "0x50414c31"
KERNEL_ARGUMENTS = "console=tty0 console=ttyS0,115200n8"
GRUB_MODULES = ("biosdisk", "part_msdos", "ext2", "linux", "search_label", "serial", "terminal", "echo")
# target path in the tree -> path inside the unpacked runtime packages
EXECUTABLES = {
    "usr/bin/python3": "usr/bin/" + PYTHON,
    "bin/busybox": "usr/bin/busybox",
    "sbin/modprobe": "usr/bin/kmod",
    "sbin/blkid": "usr/sbin/blkid",
    "sbin/losetup": "usr/sbin/losetup",
    "sbin/sfdisk": "usr/sbin/sfdisk",
    "sbin/e2fsck": "usr/sbin/e2fsck",
    "sbin/resize2fs": "usr/sbin/resize2fs",
    "pal/bin/busybox": "usr/bin/busybox",
    "pal/bin/dropbear": "usr/sbin/dropbear",
    "pal/bin/dropbearkey": "usr/bin/dropbearkey",
}
SYMLINKS = {"bin/sh": "busybox", "lib64/ld-linux-x86-64.so.2": "../" + LOADER}
# Besides `hub_instance_root.MODULES`: nothing. A module the kernel has built in is not copied.
STDLIB_EXCLUDED_DIRECTORIES = frozenset(
    {"__pycache__", "test", "tests", "idlelib", "tkinter", "turtledemo", "ensurepip", "lib2to3", "pydoc_data"}
    | {"venv", "curses", "dbm", "sqlite3", "unittest", "distutils", "config-3.12-x86_64-linux-gnu"}
)
STDLIB_EXCLUDED_EXTENSIONS = ("_sqlite3", "_tkinter", "_dbm", "_gdbm", "readline", "_curses", "_curses_panel", "nis")
STDLIB_EXCLUDED_EXTENSIONS += ("ossaudiodev", "_crypt", "audioop", "xxlimited", "xxlimited_35")
_DEB = re.compile(r"[a-z0-9][a-z0-9+.-]*_[A-Za-z0-9.+~%-]+_(amd64|all)\.deb\Z")
_SNAPSHOT = re.compile(r"[0-9]{8}T[0-9]{6}Z\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
_DRIVER_VERSION = re.compile(r"[0-9]{3}\.[0-9]{1,3}(\.[0-9]{1,3})?\Z")
_MODULE_DIRECTORY = re.compile(r"nvidia-[0-9]{3}(srv)?\Z")

CarrierError = archive.CarrierError


def validate_lock(lock) -> dict:
    """Every input of a carrier build: the builder image, the snapshot and each package archive."""
    keys = {"schema", "builder_image", "snapshot", "source_date_epoch", "kernel_release", "packages"}
    gpu = isinstance(lock, dict) and lock.get("schema") == GPU_LOCK_SCHEMA
    if gpu:
        keys |= {"driver_snapshot", "gpu"}
    if not isinstance(lock, dict) or set(lock) != keys or lock["schema"] not in (LOCK_SCHEMA, GPU_LOCK_SCHEMA):
        raise CarrierError("carrier lock: fields")
    image = lock["builder_image"]
    if (
        not isinstance(image, dict)
        or set(image) != {"reference", "platform", "digest"}
        or image["platform"] != "linux/amd64"
        or not isinstance(image["digest"], str)
        or not _DIGEST.fullmatch(image["digest"])
        or not isinstance(image["reference"], str)
        or not re.fullmatch(r"[a-z0-9./-]{1,128}:[A-Za-z0-9._-]{1,64}", image["reference"])
    ):
        raise CarrierError("carrier lock: builder image")
    if not isinstance(lock["snapshot"], str) or not _SNAPSHOT.fullmatch(lock["snapshot"]):
        raise CarrierError("carrier lock: snapshot")
    if type(lock["source_date_epoch"]) is not int or not 0 < lock["source_date_epoch"] < 2**32:
        raise CarrierError("carrier lock: source date")
    if not isinstance(lock["kernel_release"], str) or not carrier._KERNEL.fullmatch(lock["kernel_release"]):
        raise CarrierError("carrier lock: kernel release")
    packages = lock["packages"]
    if not isinstance(packages, list) or not 1 <= len(packages) <= 512:
        raise CarrierError("carrier lock: packages")
    names = set()
    prefix = "https://snapshot.ubuntu.com/ubuntu/" + lock["snapshot"] + "/pool/"
    roles, driver_prefix = ROLES, prefix
    if gpu:
        if (
            not isinstance(lock["driver_snapshot"], str)
            or not _SNAPSHOT.fullmatch(lock["driver_snapshot"])
            or lock["driver_snapshot"] == lock["snapshot"]
        ):
            raise CarrierError("carrier lock: driver snapshot")
        driver = lock["gpu"]
        if (
            not isinstance(driver, dict)
            or set(driver) != {"driver_version", "module_directory"}
            or not isinstance(driver["driver_version"], str)
            or not _DRIVER_VERSION.fullmatch(driver["driver_version"])
            or not isinstance(driver["module_directory"], str)
            or not _MODULE_DIRECTORY.fullmatch(driver["module_directory"])
            # One branch: the module directory of 535.309.01 is nvidia-535 (or nvidia-535srv).
            or driver["module_directory"][7:10] != driver["driver_version"][:3]
        ):
            raise CarrierError("carrier lock: gpu")
        roles = GPU_ROLES
        driver_prefix = "https://snapshot.ubuntu.com/ubuntu/" + lock["driver_snapshot"] + "/pool/"
    for package in packages:
        if (
            not isinstance(package, dict)
            or set(package) != {"role", "file", "sha256", "size", "url"}
            or package["role"] not in roles
            or not isinstance(package["file"], str)
            or not _DEB.fullmatch(package["file"])
            or not isinstance(package["sha256"], str)
            or not carrier._SHA256.fullmatch(package["sha256"])
            or type(package["size"]) is not int
            or not 0 < package["size"] <= 1024**3
            or not isinstance(package["url"], str)
            # The kernel and its driver are one pair from one snapshot; nothing else comes from there
            # except what is named for it (the kernel packages, which have role `runtime`).
            or not package["url"].startswith(
                (driver_prefix,) if package["role"] == "driver" else (prefix, driver_prefix)
            )
            or not package["url"].isascii()
            or any(c in package["url"] for c in " \\\"'")
        ):
            raise CarrierError("carrier lock: package record")
        if (package["role"], package["file"]) in names:
            raise CarrierError("carrier lock: package listed twice " + package["file"])
        names.add((package["role"], package["file"]))
    if gpu:
        release = lock["kernel_release"]
        kernel = [p for p in packages if p["file"].startswith(("linux-image-", "linux-modules-"))]
        if (
            not any(p["role"] == "driver" for p in packages)
            or not kernel
            or any(not p["url"].startswith(driver_prefix) or f"-{release}_" not in p["file"] for p in kernel)
        ):
            raise CarrierError("carrier lock: the kernel and the driver are not one pinned pair")
    return lock


def lock_digest(lock: dict) -> str:
    return "sha256:" + hashlib.sha256(archive.canonical_json(lock)).hexdigest()


def verify_archive(path: Path, package: dict) -> None:
    identity = archive.file_identity(path)
    if identity["sha256"] != package["sha256"] or identity["size"] != package["size"]:
        raise CarrierError("carrier input differs from the lock: " + package["file"])


def unpack(lock: dict, role: str, archives: Path, target: Path, run=archive.command) -> None:
    """Verify, then unpack, the archives of one role. No maintainer script is executed."""
    for package in sorted(lock["packages"], key=lambda item: item["file"]):
        if package["role"] != role:
            continue
        verify_archive(archives / package["file"], package)
        run(["dpkg-deb", "-x", str(archives / package["file"]), str(target)])


# --- ELF ------------------------------------------------------------------------------------------


def elf_needed(path: Path) -> list[str] | None:
    """DT_NEEDED names of a 64-bit little-endian ELF file; None for anything else."""
    data = path.read_bytes()
    if len(data) < 64 or data[:6] != b"\x7fELF\x02\x01":
        return None
    phoff, phentsize, phnum = struct.unpack_from("<Q", data, 32)[0], *struct.unpack_from("<HH", data, 54)
    loads, dynamic = [], None
    for index in range(phnum):
        kind, _, offset, vaddr, _, filesz = struct.unpack_from("<IIQQQQ", data, phoff + index * phentsize)
        if kind == 1:
            loads.append((vaddr, offset, filesz))
        elif kind == 2:
            dynamic = (offset, filesz)
    if dynamic is None:
        return []
    needed, strtab = [], None
    for position in range(dynamic[0], dynamic[0] + dynamic[1], 16):
        tag, value = struct.unpack_from("<qQ", data, position)
        if tag == 0:
            break
        if tag == 1:
            needed.append(value)
        elif tag == 5:
            strtab = value
    if not needed:
        return []
    table = next((offset + strtab - vaddr for vaddr, offset, size in loads if vaddr <= strtab < vaddr + size), None)
    if strtab is None or table is None:
        raise CarrierError("unreadable ELF dynamic section: " + path.name)
    names = []
    for value in needed:
        end = data.index(b"\0", table + value)
        names.append(data[table + value : end].decode("ascii"))
    return names


def _inside(root: Path, relative: str) -> Path:
    """A path of the unpacked packages with symlinks resolved, refused when it leaves them."""
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
        raise CarrierError("pinned packages lack " + relative)
    return resolved


def find_library(packages: Path, name: str) -> Path:
    if "/" in name or not name:
        raise CarrierError("unexpected library name " + name)
    for directory in (MULTIARCH, "lib/x86_64-linux-gnu", "usr/lib64", "lib64"):
        if (packages / directory / name).exists():
            return _inside(packages, directory + "/" + name)
    raise CarrierError("no pinned package provides the library " + name)


def copy_file(source: Path, target: Path, mode: int) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target, follow_symlinks=False)
    os.chmod(target, mode)


def add_libraries(packages: Path, tree: Path) -> list[str]:
    """Copy the transitive DT_NEEDED closure of every ELF file in the tree. Missing names fail."""
    pending = [path for path in sorted(tree.rglob("*")) if path.is_file() and not path.is_symlink()]
    copied, missing = set(), set()
    while pending:
        path = pending.pop()
        if path.name.endswith((".ko", ".ko.zst")):
            continue
        for name in elf_needed(path) or []:
            if name in copied or name in missing:
                continue
            try:
                source = find_library(packages, name)
            except CarrierError:
                missing.add(name)
                continue
            copied.add(name)
            if not (tree / MULTIARCH / name).exists():  # The loader is already there, executable.
                copy_file(source, tree / MULTIARCH / name, 0o644)
            pending.append(tree / MULTIARCH / name)
    if missing:
        raise CarrierError("no pinned package provides: " + " ".join(sorted(missing)))
    return sorted(copied)


# --- kernel modules -------------------------------------------------------------------------------


def module_name(path: str) -> str:
    return path.rsplit("/", 1)[-1].split(".ko", 1)[0].replace("-", "_")


def module_closure(dependencies: str, builtin: str, wanted) -> list[str]:
    """Paths (as in modules.dep) of the wanted loadable modules and everything they depend on."""
    table = {}
    for line in dependencies.splitlines():
        path, _, rest = line.partition(":")
        table[path] = rest.split()
    by_name = {module_name(path): path for path in table}
    built = {module_name(line) for line in builtin.splitlines() if line.strip()}
    selected, pending = set(), []
    for name in wanted:
        if name in by_name:
            pending.append(by_name[name])
        elif name not in built:
            raise CarrierError("the pinned kernel has no module " + name)
    while pending:
        path = pending.pop()
        if path not in selected:
            selected.add(path)
            pending.extend(table[path])
    return sorted(selected)


def add_modules(packages: Path, tree: Path, release: str, run=archive.command) -> list[str]:
    source = packages / "lib/modules" / release
    if not source.is_dir():
        source = packages / "usr/lib/modules" / release
    run(["depmod", "-b", str(source.parents[2]), release])
    selected = module_closure(
        (source / "modules.dep").read_text(), (source / "modules.builtin").read_text(), guest.MODULES
    )
    target = tree / "lib/modules" / release
    for relative in selected:
        copy_file(source / relative, target / relative, 0o644)
    chosen = set(selected)
    order = [line for line in (source / "modules.order").read_text().splitlines() if line in chosen]
    target.mkdir(parents=True, exist_ok=True)
    (target / "modules.order").write_text("".join(line + "\n" for line in order))
    for name in ("modules.builtin", "modules.builtin.modinfo"):
        copy_file(source / name, target / name, 0o644)
    run(["depmod", "-b", str(tree), release])
    for path in target.iterdir():
        if path.is_file():
            os.chmod(path, 0o644)
    return selected


# --- runtime tree ---------------------------------------------------------------------------------


def add_python(packages: Path, tree: Path) -> None:
    source = packages / "usr/lib" / PYTHON
    for directory, names, files in os.walk(source):
        names[:] = sorted(name for name in names if name not in STDLIB_EXCLUDED_DIRECTORIES)
        relative = Path(directory).relative_to(source)
        for name in sorted(files):
            path = Path(directory) / name
            if (
                path.is_symlink()
                or name.endswith((".pyc", ".a"))
                or name.split(".", 1)[0] in STDLIB_EXCLUDED_EXTENSIONS
            ):
                continue
            copy_file(path, tree / "usr/lib" / PYTHON / relative / name, 0o644)


def ca_bundle(packages: Path) -> bytes:
    """The Mozilla set of the pinned ca-certificates package, concatenated in name order."""
    certificates = sorted((packages / "usr/share/ca-certificates/mozilla").glob("*.crt"))
    if len(certificates) < 50:
        raise CarrierError("pinned ca-certificates package is incomplete")
    return b"".join(path.read_bytes().rstrip(b"\n") + b"\n" for path in certificates)


def tree_pins(tree: Path, release: str) -> dict:
    pins = {"schema": carrier.PINS_SCHEMA, "kernel_release": release, "files": {}, "symlinks": {}}
    for path in sorted(tree.rglob("*")):
        relative = path.relative_to(tree).as_posix()
        if path.is_symlink():
            pins["symlinks"][relative] = os.readlink(path)
        elif path.is_file():
            pins["files"][relative] = archive.file_identity(path)
    return pins


def relocate_ssh_tools(tree: Path, run=archive.command) -> None:
    """Make normal exec and Dropbear's per-connection fexecve use the same carrier runtime."""
    for name in ("dropbear", "dropbearkey"):
        run(
            [
                "patchelf",
                "--set-interpreter",
                f"{guest.CARRIER_VIEW}/{LOADER}",
                # RPATH (not RUNPATH) also covers transitive DT_NEEDED dependencies.
                "--force-rpath",
                "--set-rpath",
                f"{guest.CARRIER_VIEW}/{MULTIARCH}",
                "--no-default-lib",
                str(tree / "pal/bin" / name),
            ]
        )


def build_tree(packages: Path, tree: Path, release: str, run=archive.command, *, extend=None) -> dict:
    """`extend(tree)` adds a variant's own files before the tree is pinned; the CPU carrier has none."""
    tree.mkdir(mode=0o755)
    for target, source in EXECUTABLES.items():
        copy_file(_inside(packages, source), tree / target, 0o755)
    copy_file(_inside(packages, LOADER), tree / LOADER, 0o755)
    add_python(packages, tree)
    modules = add_modules(packages, tree, release, run)
    libraries = add_libraries(packages, tree)
    relocate_ssh_tools(tree, run)
    bundle = tree / guest.CA_BUNDLE.lstrip("/")
    bundle.parent.mkdir(parents=True, exist_ok=True)
    bundle.write_bytes(ca_bundle(packages))
    os.chmod(bundle, 0o644)
    for link, destination in SYMLINKS.items():
        (tree / link).parent.mkdir(parents=True, exist_ok=True)
        (tree / link).symlink_to(destination)
    if extend is not None:
        extend(tree)
    for path in tree.rglob("*"):
        if path.is_dir() and not path.is_symlink():
            os.chmod(path, 0o755)
    return {"pins": tree_pins(tree, release), "modules": modules, "libraries": libraries}


# --- disk -----------------------------------------------------------------------------------------


def grub_configuration() -> str:
    """Embedded in the core image: no prefix directory and no file on the disk is consulted."""
    return (
        "serial --unit=0 --speed=115200\n"
        "terminal_output serial console\n"
        f"search.fs_label {BOOT_LABEL} root\n"
        "echo palimpsest-carrier: loading kernel\n"
        f"linux /vmlinuz {KERNEL_ARGUMENTS}\n"
        "initrd /initrd.img\n"
        "boot\n"
    )


def embed_grub(disk: Path, boot_image: bytes, core_image: bytes) -> None:
    """What `grub-bios-setup` does for an MBR disk, without a block device.

    `boot.img` goes to sector 0 around the partition table; its default pointer names sector 1,
    where `core.img` starts, and the default block list in the first core sector names sector 2.
    Both defaults are asserted instead of assumed.
    """
    if len(boot_image) != SECTOR or boot_image[510:] != b"\x55\xaa":
        raise CarrierError("unexpected GRUB boot image")
    if struct.unpack_from("<Q", boot_image, 0x5C)[0] != 1:
        raise CarrierError("GRUB boot image does not point at sector 1")
    sectors = -(-len(core_image) // SECTOR)
    start, length, segment = struct.unpack_from("<QHH", core_image, SECTOR - 12)
    if start != 2 or length != sectors - 1 or segment != 0x820:
        raise CarrierError("unexpected GRUB core image block list")
    if 1 + sectors > FIRST_SECTOR:
        raise CarrierError("GRUB core image does not fit before the first partition")
    with disk.open("r+b") as stream:
        table = stream.read(SECTOR)
        if table[510:] != b"\x55\xaa":
            raise CarrierError("disk has no partition table")
        stream.seek(0)
        stream.write(boot_image[:440] + table[440:])
        stream.seek(SECTOR)
        stream.write(core_image + b"\0" * (sectors * SECTOR - len(core_image)))


def partition_script(assets: int = 0) -> bytes:
    """`assets` bytes (a whole number of MiB) of read-only driver data between boot and state.

    The state partition stays the last one in both layouts, because the guest grows it.
    """
    if assets % 1024**2 or assets < 0:
        raise CarrierError("driver partition is not a whole number of MiB")
    boot, state = BOOT_BYTES // SECTOR, STATE_BYTES // SECTOR
    middle = f"start={FIRST_SECTOR + boot}, size={assets // SECTOR}, type=da\n" if assets else ""
    return (
        f"label: dos\nlabel-id: {DISK_ID}\nunit: sectors\n"
        f"start={FIRST_SECTOR}, size={boot}, type=83, bootable\n" + middle + ""
        f"start={FIRST_SECTOR + boot + assets // SECTOR}, size={state}, type=83\n"
    ).encode()


def make_filesystem(target: Path, kind: str, label: str, uuid: str, size: int, epoch: int, source: Path | None) -> None:
    argv = ["mke2fs", "-q", "-F", "-t", kind, "-L", label, "-U", uuid, "-m", "0", "-b", "4096"]
    argv += [
        "-E",
        f"hash_seed={uuid},root_owner=0:0,lazy_itable_init=0" + (",lazy_journal_init=0" if kind == "ext4" else ""),
    ]
    if source is not None:
        argv += ["-d", str(source)]
    argv += [str(target), str(size // 4096)]
    done = subprocess.run(
        argv, capture_output=True, check=False, env={**archive.SAFE_ENV, "E2FSPROGS_FAKE_TIME": str(epoch)}
    )
    if done.returncode:
        raise CarrierError("mke2fs failed: " + done.stderr[-2048:].decode("utf-8", "replace"))


def normalize_boot_ctimes(filesystem: Path, paths: tuple[str, ...], epoch: int) -> None:
    # mke2fs -d copies each source inode's ctime, which utime cannot set. debugfs in the
    # digest-pinned builder can set it after population; re-read because some debugfs command
    # failures still return zero.
    env = {**archive.SAFE_ENV, "E2FSPROGS_FAKE_TIME": str(epoch)}
    for path in paths:
        subprocess.run(
            ["debugfs", "-w", "-R", f"set_inode_field /{path} ctime @{epoch}", str(filesystem)],
            check=True,
            capture_output=True,
            env=env,
        )
        stat = subprocess.run(
            ["debugfs", "-R", f"stat /{path}", str(filesystem)],
            check=True,
            capture_output=True,
            env=env,
        ).stdout
        if not re.search(rb"(?m)^\s*ctime: 0x" + f"{epoch:08x}".encode() + rb":00000000\b", stat):
            raise CarrierError("cannot normalize boot filesystem ctime: " + path)


def build_disk(
    work: Path, kernel: Path, initramfs: Path, manifest: dict, disk: Path, epoch: int, assets: Path | None = None
) -> dict:
    """Partitioned raw disk: GRUB, the boot filesystem and a minimal `PAL-STATE` that PID 1 grows.

    `assets` (GPU variant only) is a SquashFS image written to a partition of its own, padded to a
    whole MiB, between the two.
    """
    extra = 0 if assets is None else -(-assets.stat().st_size // 1024**2) * 1024**2
    run = archive.command
    boot = work / "boot"
    boot.mkdir()
    copy_file(kernel, boot / "vmlinuz", 0o644)
    copy_file(initramfs, boot / "initrd.img", 0o644)
    (boot / "carrier-manifest.json").write_bytes(archive.canonical_json(manifest) + b"\n")
    os.chmod(boot / "carrier-manifest.json", 0o644)
    for path in (boot, *boot.iterdir()):
        os.utime(path, (epoch, epoch))
    make_filesystem(work / "boot.img", "ext2", BOOT_LABEL, BOOT_UUID, BOOT_BYTES, epoch, boot)
    normalize_boot_ctimes(work / "boot.img", ("carrier-manifest.json", "initrd.img", "vmlinuz"), epoch)
    make_filesystem(work / "state.img", "ext4", guest.STATE_LABEL, STATE_UUID, STATE_BYTES, epoch, None)
    (work / "grub.cfg").write_text(grub_configuration())
    run(
        ["grub-mkimage", "-O", "i386-pc", "-p", "/grub", "-c", str(work / "grub.cfg"), "-o", str(work / "core.img")]
        + list(GRUB_MODULES)
    )
    total = FIRST_SECTOR * SECTOR + BOOT_BYTES + extra + STATE_BYTES
    with disk.open("xb") as stream:
        stream.truncate(total)
    run(["sfdisk", "--quiet", "--no-reread", "--no-tell-kernel", str(disk)], data=partition_script(extra))
    embed_grub(disk, Path("/usr/lib/grub/i386-pc/boot.img").read_bytes(), (work / "core.img").read_bytes())
    parts = [(work / "boot.img", FIRST_SECTOR * SECTOR)]
    if assets is not None:
        parts.append((assets, FIRST_SECTOR * SECTOR + BOOT_BYTES))
    parts.append((work / "state.img", FIRST_SECTOR * SECTOR + BOOT_BYTES + extra))
    with disk.open("r+b") as stream:
        for path, offset in parts:
            stream.seek(offset)
            with path.open("rb") as source:
                shutil.copyfileobj(source, stream, 4 * 1024**2)
        stream.flush()
        os.fsync(stream.fileno())
    return {
        "disk": archive.file_identity(disk),
        "kernel": archive.file_identity(boot / "vmlinuz"),
        "grub_core": archive.file_identity(work / "core.img"),
        "partition_table": "dos",
        "firmware": "bios",
        "boot_label": BOOT_LABEL,
        "state_label": guest.STATE_LABEL,
        "kernel_arguments": KERNEL_ARGUMENTS,
    }


def build(lock: dict, archives: Path, work: Path, output: Path, sources: Path | None = None) -> dict:
    """The whole carrier from verified archives. `work` must be an empty Linux directory."""
    validate_lock(lock)
    release = lock["kernel_release"]
    packages = work / "packages"
    packages.mkdir()
    unpack(lock, "runtime", archives, packages)
    gpu = None
    if lock["schema"] == GPU_LOCK_SCHEMA:
        from . import hub_instance_carrier_gpu  # Only the GPU variant needs it, and its tools.

        gpu = hub_instance_carrier_gpu.prepare(lock, archives, work, packages)
    result = build_tree(packages, work / "tree", release, extend=None if gpu is None else gpu.extend)
    pins = result["pins"]
    initramfs = output / "initrd.img"
    variant = {} if gpu is None else {"modules": carrier.GPU_GUEST_MODULES, "init": carrier.GPU_INIT}
    manifest = carrier.build_initramfs(work / "tree", pins, work / "stage", initramfs, sources, **variant)
    manifest["lock_digest"] = lock_digest(lock)
    manifest["kernel_modules"] = result["modules"]
    if gpu is not None:
        manifest["gpu"] = gpu.record
    disk = build_disk(
        work, _inside(packages, "boot/vmlinuz-" + release), initramfs, manifest, output / "disk.raw",
        lock["source_date_epoch"], None if gpu is None else gpu.assets,
    )  # fmt: skip
    document = {"schema": DISK_MANIFEST_SCHEMA, **manifest, **disk}
    (output / "pins.json").write_bytes(archive.canonical_json(pins) + b"\n")
    (output / "manifest.json").write_bytes(json.dumps(document, indent=1, sort_keys=True).encode() + b"\n")
    shutil.copyfile(_inside(packages, "boot/vmlinuz-" + release), output / "vmlinuz")
    return document


# --- receipts beside the output (host side) -------------------------------------------------------

SOURCE_SCHEMA = "palimpsest.instance.oci-root.carrier-source.v1"


def source_state(repository: Path, run=subprocess.run) -> dict:
    """Which commit a carrier was built from and whether the working tree was exactly that commit.

    The builder mounts the working tree, not a commit: a disk built with uncommitted or untracked
    files cannot be reproduced from the commit it names. `clean` is false whenever that cannot be
    ruled out, including when Git itself cannot be asked.
    """

    def git(*arguments: str) -> str | None:
        try:
            done = run(["git", "-C", str(repository), *arguments], capture_output=True, text=True, check=False)
        except OSError:
            return None
        return done.stdout if done.returncode == 0 else None

    commit = (git("rev-parse", "--verify", "HEAD") or "").strip()
    status = git("status", "--porcelain", "--untracked-files=all")
    known = bool(re.fullmatch(r"[0-9a-f]{40,64}", commit)) and status is not None
    changed = len(status.splitlines()) if status is not None else None
    return {
        "schema": SOURCE_SCHEMA,
        "commit": commit if known else None,
        "clean": known and changed == 0,
        "changed_paths": changed,
    }


def write_receipts(output: Path, document: dict, before: dict, after: dict) -> dict:
    """`disk.raw.sha256` (for `sha256sum -c`) and `source.json`, next to the disk and not inside it.

    The digest is taken from the file on disk again and must equal what the build reported.
    `before` and `after` are `source_state` around the build: the tree counts as clean only when
    both are clean and name the same commit.
    """
    identity = archive.file_identity(output / "disk.raw")
    if identity["sha256"] != document["disk"]["sha256"] or identity["size"] != document["disk"]["size"]:
        raise CarrierError("disk.raw differs from its manifest")
    source = {
        **before,
        "clean": bool(before["clean"] and after["clean"] and before["commit"] == after["commit"]),
        "changed_paths": max(before["changed_paths"] or 0, after["changed_paths"] or 0)
        if before["changed_paths"] is not None and after["changed_paths"] is not None
        else None,
        "disk_sha256": identity["sha256"],
        "lock_digest": document["lock_digest"],
    }
    if "gpu" in document:
        # What the GPU variant is made of, and the Hub carrier record that names this disk's
        # driver and size (the Glance id and the Glance hash are the operator's to add).
        source["variant"] = "gpu"
        source["kernel_release"] = document["kernel_release"]
        source["disk_bytes"] = identity["size"]
        source["gpu"] = document["gpu"]
        source["hub_carrier"] = {
            "contract": document["contract"],
            "gpu_driver_version": document["gpu"]["driver_version"],
            "disk_bytes": str(identity["size"]),
        }
    (output / "disk.raw.sha256").write_text(identity["sha256"] + "  disk.raw\n")
    (output / "source.json").write_bytes(json.dumps(source, indent=1, sort_keys=True).encode() + b"\n")
    return source


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--lock", type=Path, required=True)
    parser.add_argument("--archives", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if sys.platform != "linux" or os.geteuid() != 0:
        print("carrier build refused: a root Linux build container is required", file=sys.stderr)
        return 2
    try:
        document = build(json.loads(args.lock.read_text()), args.archives, args.work, args.output)
    except CarrierError as error:
        print("carrier build failed: " + str(error), file=sys.stderr)
        return 1
    shown = ("kernel_release", "lock_digest", "disk", "initramfs", *(("gpu",) if "gpu" in document else ()))
    print(json.dumps({key: document[key] for key in shown}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
