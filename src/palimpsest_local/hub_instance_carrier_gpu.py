"""The driver partition of the GPU variant of the Hub `oci-root` carrier. Linux builder half.

`hub_instance_carrier_build.build` calls `prepare` when its lock has `GPU_LOCK_SCHEMA`. From the
lock's `driver` archives (Ubuntu's `linux-objects-nvidia-*`, `linux-signatures-nvidia-*`,
`libnvidia-compute-*`, `nvidia-utils-*`, all verified against their SHA-256 first) it makes one
SquashFS image and the small record PID 1 checks it against:

1. the kernel modules are linked the way the distribution's own `linux-modules-nvidia-*` package
   does at installation: the package's `BUILD` script joins the shipped objects, compares each
   result with the package's `SHA256SUMS` and appends Canonical's detached signature. No compiler
   runs and nothing is built from source. Each module must then name the lock's driver version
   and kernel release and end in a signature;
2. `nvidia` and `nvidia_uvm`, and any kernel module they depend on, go to `lib/modules/<release>`
   of the image with indexes from `depmod`. Every symbol the two modules import must be exported
   by the pinned kernel (its `System.map`) or by a module that is staged with them: a module that
   would stop with `Unknown symbol` on a real GPU stops the build instead. Local emulation has no
   device, so `nvidia_uvm` is never loaded there and this is the only check of its imports;
3. the driver's shared libraries and `nvidia-smi` go to `usr/local/nvidia/{lib,bin}`. Only NVIDIA's
   own library names are accepted, and every `DT_NEEDED` of a staged file must be another staged
   file or one of `IMAGE_LIBRARIES` (the C library family, which the image supplies). So the
   directory can be put on an image's library path without replacing a library of the image;
4. `mksquashfs` with a fixed time, owner and one processor: the same lock gives the same bytes.

The image is not in the initramfs (it would be held in memory): `build_disk` writes it to a
partition of its own, and the initramfs gets `etc/palimpsest/gpu.json` with its size and SHA-256.
What `nvidia-smi` needs of the C library is added to the carrier's own runtime, where PID 1 runs
it before the image is the root.

Nothing here loads a module or talks to a device; whether the result computes is a live question.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from . import hub_instance_carrier_build as build
from . import hub_instance_gpu as guest_gpu
from . import nova_boot_carrier as archive

CarrierError = archive.CarrierError
# Partition 2 of the carrier disk; `PAL-STATE` follows it and stays the last one.
PARTITION = 2
MODULE_FILES = {"nvidia": "nvidia.ko", "nvidia_uvm": "nvidia-uvm.ko"}
SIGNATURE_MARKER = b"~Module signature appended~\n"
# NVIDIA's own libraries; anything else in the driver packages' library directory stops the build.
LIBRARY = re.compile(r"lib(cuda|cudadebugger|nvidia-[a-z0-9]+(-[a-z0-9]+)*)\.so(\.[0-9]+)*\Z")
# What the driver's files may need from the root they run in. Never copied into the driver directory.
IMAGE_LIBRARIES = frozenset(
    {"libc.so.6", "libm.so.6", "libdl.so.2", "libpthread.so.0", "librt.so.1", "libgcc_s.so.1", "ld-linux-x86-64.so.2"}
    | {"libutil.so.1", "libcrypto.so.3", "libcrypto.so.1.1"}
)
PACKER_ARGUMENTS = (
    "-noappend",
    "-no-progress",
    "-all-root",
    "-no-xattrs",
    "-no-exports",
    "-comp",
    "zstd",
    "-Xcompression-level",
    "19",
    "-b",
    "1048576",
    "-processors",
    "1",
)


@dataclass(frozen=True)
class Plan:
    """What the disk builder needs of the driver partition."""

    assets: Path
    record: dict
    document: dict
    runtime_libraries: tuple[str, ...]
    packages: Path

    def extend(self, tree: Path) -> None:
        """Into the initramfs tree, before it is pinned: the record and the tool's C library needs."""
        target = tree / guest_gpu.ASSETS_FILE.lstrip("/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(archive.canonical_json(self.document) + b"\n")
        os.chmod(target, 0o644)
        for name in self.runtime_libraries:
            if not (tree / build.MULTIARCH / name).exists():
                build.copy_file(build.find_library(self.packages, name), tree / build.MULTIARCH / name, 0o644)
        build.add_libraries(self.packages, tree)  # ...and whatever those need in turn.


def link_modules(driver: Path, release: str, directory: str, run=subprocess.run) -> Path:
    """Run the package's own `BUILD`: link, compare with `SHA256SUMS`, append the signatures."""
    bits = driver / "lib/modules" / release / "kernel" / directory / "bits"
    if not (bits / "BUILD").is_file() or not (bits / "SHA256SUMS").is_file():
        raise CarrierError("driver packages lack the module objects for " + release + " " + directory)
    if not all((bits / (name + ".sig")).is_file() for name in MODULE_FILES.values()):
        raise CarrierError("driver packages lack the module signatures for " + release + " " + directory)
    done = run(["sh", "./BUILD"], cwd=bits, capture_output=True, env=archive.SAFE_ENV, check=False)
    if done.returncode:
        raise CarrierError("linking the driver modules failed: " + done.stderr[-2048:].decode("utf-8", "replace"))
    return bits.parent


def module_facts(path: Path, release: str, version: str, run=archive.command) -> dict:
    """A linked module is this driver for this kernel and carries a signature, or the build stops."""
    with path.open("rb") as stream:
        stream.seek(-len(SIGNATURE_MARKER), os.SEEK_END)
        if stream.read() != SIGNATURE_MARKER:
            raise CarrierError("driver module is not signed: " + path.name)

    def field(name: str) -> str:
        return run(["modinfo", "-F", name, str(path)]).decode("utf-8", "replace").strip()

    if field("version") != version:
        raise CarrierError("driver module version differs from the lock: " + path.name)
    if not field("vermagic").startswith(release + " "):
        raise CarrierError("driver module was built for another kernel: " + path.name)
    signer = field("signer")
    if not signer:
        raise CarrierError("driver module signer is unreadable: " + path.name)
    return {**archive.file_identity(path), "signer": signer[:128]}


def unresolved_symbols(report: str, modules) -> list[str]:
    """`module: symbol` for every `needs unknown symbol` line of `depmod -e` about one of `modules`.

    The pinned kernel's own modules are not judged here: several of them import from packages the
    carrier does not ship (`linux-modules-extra`), and the carrier never loads those.
    """
    found = []
    for line in report.splitlines():
        subject, marker, symbol = line.partition(" needs unknown symbol ")
        name = subject.rsplit("/", 1)[-1]
        if marker and name in modules:
            found.append(name + ": " + symbol.strip()[:128])
    return sorted(set(found))


def check_symbols(root: Path, kernel: Path, release: str, run=subprocess.run) -> None:
    """Stop the build when a driver module imports a symbol that nothing in `root` exports."""
    system_map = kernel / "boot" / ("System.map-" + release)
    if not system_map.is_file():
        raise CarrierError("pinned packages lack the kernel's System.map for " + release)
    argv = ["depmod", "-n", "-e", "-F", str(system_map), "-b", str(root), release]
    done = run(argv, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=archive.SAFE_ENV, check=False)
    if done.returncode:
        raise CarrierError("checking the driver modules' symbols failed")
    missing = unresolved_symbols(done.stderr.decode("utf-8", "replace"), set(MODULE_FILES.values()))
    if missing:
        raise CarrierError("driver modules import symbols the pinned kernel lacks: " + "; ".join(missing[:8]))


def stage_modules(
    built: Path, kernel: Path, staging: Path, lock: dict, work: Path, run=archive.command, check=check_symbols
) -> dict:
    """The two modules and their kernel dependencies, with `depmod` indexes of their own."""
    release, directory = lock["kernel_release"], lock["gpu"]["module_directory"]
    source = kernel / "lib/modules" / release
    if not source.is_dir():
        source = kernel / "usr/lib/modules" / release
    # Dependencies are resolved against the whole pinned kernel, in a scratch tree of hard links.
    scratch = work / "gpu-modules/lib/modules" / release
    shutil.copytree(source, scratch, copy_function=os.link, symlinks=True)
    for name in MODULE_FILES.values():
        build.copy_file(built / name, scratch / "kernel" / directory / name, 0o644)
    run(["depmod", "-b", str(work / "gpu-modules"), release])
    check(work / "gpu-modules", kernel, release)
    selected = build.module_closure(
        (scratch / "modules.dep").read_text(), (scratch / "modules.builtin").read_text(), guest_gpu.MODULES
    )
    wanted = {f"kernel/{directory}/{name}" for name in MODULE_FILES.values()}
    if not wanted <= set(selected):
        raise CarrierError("the driver modules are not the ones depmod resolves")
    target = staging / "lib/modules" / release
    facts = {}
    for relative in selected:
        build.copy_file(scratch / relative, target / relative, 0o644)
        if relative in wanted:
            facts[relative] = module_facts(target / relative, release, lock["gpu"]["driver_version"], run)
        else:
            facts[relative] = archive.file_identity(target / relative)
    (target / "modules.order").write_text("".join(line + "\n" for line in selected))
    for name in ("modules.builtin", "modules.builtin.modinfo"):
        build.copy_file(scratch / name, target / name, 0o644)
    run(["depmod", "-b", str(staging), release])
    for path in target.iterdir():
        if path.is_file():
            os.chmod(path, 0o644)
    return facts


def stage_userspace(driver: Path, staging: Path, version: str) -> tuple[dict, list[str]]:
    """NVIDIA's libraries and `nvidia-smi`, and the names they need from the root they run in."""
    source = driver / build.MULTIARCH
    root = staging / guest_gpu.DRIVER_ROOT
    (root / "lib").mkdir(parents=True)
    staged, links = {}, {}
    for path in sorted(source.iterdir()) if source.is_dir() else []:
        name = path.name
        if not LIBRARY.fullmatch(name):
            raise CarrierError("unexpected file in the driver library directory: " + name)
        if path.is_symlink():
            links[name] = os.readlink(path)
        elif path.is_file():
            if not name.endswith(".so." + version):
                raise CarrierError("driver library is not version " + version + ": " + name)
            build.copy_file(path, root / "lib" / name, 0o644)
            staged[name] = archive.file_identity(root / "lib" / name)
        else:
            raise CarrierError("unexpected entry in the driver library directory: " + name)
    for name, destination in sorted(links.items()):
        if destination not in staged and destination not in links:
            raise CarrierError("driver library link leaves the directory: " + name)
        (root / "lib" / name).symlink_to(destination)
    if not {"libcuda.so.1", "libnvidia-ml.so.1"} <= set(links):
        raise CarrierError("driver packages lack libcuda.so.1 or libnvidia-ml.so.1")
    tool = driver / "usr/bin" / guest_gpu.TOOL
    if not tool.is_file() or tool.is_symlink():
        raise CarrierError("driver packages lack " + guest_gpu.TOOL)
    build.copy_file(tool, root / "bin" / guest_gpu.TOOL, 0o755)
    staged["bin/" + guest_gpu.TOOL] = archive.file_identity(root / "bin" / guest_gpu.TOOL)
    (root / "lib64").symlink_to("lib")  # NVIDIA's images name both directories.
    provided = set(staged) | set(links)
    needed, foreign = set(), set()
    for path in sorted((root / "lib").iterdir()) + [root / "bin" / guest_gpu.TOOL]:
        if path.is_symlink():
            continue
        names = build.elf_needed(path)
        if names is None:
            raise CarrierError("driver file is not a 64-bit ELF: " + path.name)
        for name in names:
            if name in provided:
                continue
            (needed if name in IMAGE_LIBRARIES else foreign).add(name)
    if foreign:
        raise CarrierError("driver files need libraries outside the C library family: " + " ".join(sorted(foreign)))
    return {"files": staged, "links": dict(sorted(links.items()))}, sorted(needed)


def tool_libraries(staging: Path) -> tuple[str, ...]:
    """What the carrier's own runtime must hold so that PID 1 can run `nvidia-smi`."""
    root = staging / guest_gpu.DRIVER_ROOT
    names = set(build.elf_needed(root / "bin" / guest_gpu.TOOL) or [])
    names |= set(build.elf_needed((root / "lib/libnvidia-ml.so.1").resolve()) or [])
    return tuple(sorted(name for name in names if name in IMAGE_LIBRARIES and not name.startswith("ld-linux")))


def pack(staging: Path, target: Path, epoch: int, run=archive.command) -> None:
    for path in (staging, *staging.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            os.chmod(path, 0o755)
    run(["mksquashfs", str(staging), str(target), *PACKER_ARGUMENTS, "-mkfs-time", str(epoch), "-all-time", str(epoch)])


def prepare(lock: dict, archives: Path, work: Path, packages: Path) -> Plan:
    """Unpack the driver archives, build the partition image and describe it."""
    release, driver_version = lock["kernel_release"], lock["gpu"]["driver_version"]
    driver = work / "driver"
    driver.mkdir()
    build.unpack(lock, "driver", archives, driver)
    built = link_modules(driver, release, lock["gpu"]["module_directory"])
    staging = work / "gpu"
    staging.mkdir()
    modules = stage_modules(built, packages, staging, lock, work)
    userspace, image_libraries = stage_userspace(driver, staging, driver_version)
    runtime_libraries = tool_libraries(staging)
    assets = work / "gpu.squashfs"
    pack(staging, assets, lock["source_date_epoch"])
    identity = archive.file_identity(assets)
    document = {
        "schema": guest_gpu.ASSETS_SCHEMA,
        "driver_version": driver_version,
        "kernel_release": release,
        "partition": PARTITION,
        "assets": {"sha256": identity["sha256"], "size": identity["size"]},
    }
    guest_gpu.validate_assets(document)
    record = {
        **{key: document[key] for key in ("driver_version", "partition", "assets")},
        "module_directory": lock["gpu"]["module_directory"],
        "driver_snapshot": lock["driver_snapshot"],
        "modules": modules,
        "userspace": userspace,
        "image_libraries": image_libraries,
        "packages": sorted(
            (
                {"file": package["file"], "sha256": package["sha256"]}
                for package in lock["packages"]
                if package["role"] == "driver" or package["file"].startswith(("linux-image-", "linux-modules-"))
            ),
            key=lambda item: item["file"],
        ),
    }
    return Plan(assets, record, document, runtime_libraries, packages)
