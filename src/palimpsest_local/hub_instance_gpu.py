"""PID 1 of the GPU variant of the Hub `oci-root` carrier. Not run on a GPU by its author.

Only the GPU carrier contains this file, and its `/init` starts here. The CPU carrier's four guest
modules are staged unchanged next to it; this module extends `hub_instance_root` from outside
(`install`) so that those files, and with them the CPU carrier's bytes, stay what was qualified:

* the spec may carry `gpu: {driver_version, device_count}` (the CPU carrier refuses the key with
  `spec_fields`); it is kept for a reboot like the rest of the spec;
* without that key nothing here runs and the boot is the CPU carrier's;
* with it, after the instance is identified and before any layer is downloaded, PID 1 verifies the
  carrier's read-only driver partition against the digest pinned in the initramfs, mounts it,
  loads `nvidia` and `nvidia_uvm` from it, compares the loaded driver version and the number of
  devices with the request, creates the device nodes from the majors and minors the kernel reports,
  and asks the driver's own `nvidia-smi` through the carrier's loader and C library;
* then the driver's programs and libraries are bound read-only at `/usr/local/nvidia` of the
  composed root. The upper layer gets a mount point, one `ld.so.conf.d` file and one link
  `/usr/local/bin/nvidia-smi`; no image layer is changed. After the root switch the image's own
  `ldconfig` rebuilds its cache, which is what SSH sessions and other users resolve through; the
  workload additionally gets `PATH` and `LD_LIBRARY_PATH` entries appended after the image's own.
  The driver directory holds NVIDIA's libraries only, never a C library, so no library of the image
  is replaced.

Every failure is one fixed code of `GPU_CODES` (or a code of the CPU boot) and ends the boot like
any other: console line, error result while the capability is held, hold. Nothing falls back to a
run without the GPU. The same sequence runs on every boot.

Unit tests cover the pure functions and the order of effects with injected syscalls. Local QEMU TCG
has no NVIDIA device: it exercises the partition check, the mount, running `nvidia-smi -h` and the
kernel's refusal to initialise the module without a device, and nothing after that.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

try:  # Package import in tests and tools; flat files in the carrier's /bootstrap.
    from . import hub_instance_root as guest
except ImportError:  # Flat files in the carrier; covered by the carrier staging test.
    # `python3 -I` does not put the script's directory on sys.path, so the sibling is named here.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import hub_instance_root as guest

precedent = guest.precedent
fail = guest.fail
BootError = guest.BootError

ASSETS_SCHEMA = "palimpsest.instance.oci-root.gpu-assets.v1"
# Written by the builder into the initramfs: which partition holds the driver and what it hashes to.
ASSETS_FILE = "/etc/palimpsest/gpu.json"
# The driver partition, mounted read-only under the carrier's reserved directory.
MOUNT = guest.RESERVED_ROOT + "/gpu"
# Where the driver's `bin` and `lib` are, in the driver partition and in the composed root. NVIDIA's
# own CUDA images already name this directory in `PATH`, `LD_LIBRARY_PATH` and `ld.so.conf.d`.
DRIVER_ROOT = "usr/local/nvidia"
TARGET = "/" + DRIVER_ROOT
MODULES = ("nvidia", "nvidia_uvm")
TOOL = "nvidia-smi"
TOOL_LINK = ("usr", "local", "bin")
LIBRARY_CONFIGURATION = "zz-palimpsest-nvidia.conf"
# The carrier's own loader and C library run the driver's tool before the image is the root.
CARRIER_LOADER = "/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2"
CARRIER_LIBRARIES = "/usr/lib/x86_64-linux-gnu"
LDCONFIG = ("/sbin/ldconfig", "/usr/sbin/ldconfig")
DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
PCI_VENDOR = "0x10de"
MAX_DEVICES = 16
GPU_CODES = (
    "gpu_spec",
    "gpu_assets_manifest",
    "gpu_kernel_mismatch",
    "gpu_driver_version_mismatch",
    "gpu_assets_missing",
    "gpu_assets_digest_mismatch",
    "gpu_tool_unusable",
    "gpu_device_absent",
    "gpu_module_load_failed",
    "gpu_device_count_mismatch",
    "gpu_device_major",
    "gpu_device_identity",
    "gpu_smi_failed",
    "gpu_smi_output",
    "gpu_unsafe_mountpoint",
    "gpu_mountpoint_occupied",
)
_VERSION = re.compile(r"[0-9]{3}\.[0-9]{1,3}(\.[0-9]{1,3})?\Z")
_UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_INSTALLED: dict = {}


def validate_gpu(value) -> dict:
    """The request as the Hub renders it for this mode: the profile's driver and device count."""
    if (
        not isinstance(value, dict)
        or set(value) != {"driver_version", "device_count"}
        or not isinstance(value["driver_version"], str)
        or not _VERSION.fullmatch(value["driver_version"])
        or type(value["device_count"]) is not int
        or not 1 <= value["device_count"] <= MAX_DEVICES
    ):
        fail("gpu_spec")
    return value


def validate_assets(document) -> dict:
    """The builder's record of the driver partition. Read from the initramfs, so from the pins."""
    release = document.get("kernel_release") if isinstance(document, dict) else None
    record = document.get("assets") if isinstance(document, dict) else None
    if (
        not isinstance(document, dict)
        or set(document) != {"schema", "driver_version", "kernel_release", "partition", "assets"}
        or document["schema"] != ASSETS_SCHEMA
        or not isinstance(document["driver_version"], str)
        or not _VERSION.fullmatch(document["driver_version"])
        or not isinstance(release, str)
        or not re.fullmatch(r"[0-9][A-Za-z0-9.+~_-]{0,63}", release)
        or type(document["partition"]) is not int
        or not 1 <= document["partition"] <= 4
        or not isinstance(record, dict)
        or set(record) != {"sha256", "size"}
        or not isinstance(record["sha256"], str)
        or not _SHA256.fullmatch(record["sha256"])
        or type(record["size"]) is not int
        or not 4096 <= record["size"] <= 4 * 1024**3
    ):
        fail("gpu_assets_manifest")
    return document


def load_assets(path: str = ASSETS_FILE) -> dict:
    try:
        return validate_assets(precedent.strict_json(precedent.read_regular(path, maximum=4096)))
    except (BootError, OSError, ValueError):
        fail("gpu_assets_manifest")


def assets_device(state_device: str, number: int, sysfs: str = "/sys/class/block") -> str:
    """The driver partition: partition `number` of the disk that holds `PAL-STATE`. From sysfs only."""
    disk, own = guest.partition_of(state_device, sysfs)
    base = os.path.basename(disk)
    if own != number:
        try:
            names = sorted(os.listdir(os.path.join(sysfs, base)))
        except OSError:
            names = []
        for name in names:
            try:
                found = int(Path(sysfs, base, name, "partition").read_text().strip())
            except (OSError, ValueError):
                continue
            if found == number and precedent._SAFE_NAME.fullmatch(name):
                return "/dev/" + name
    fail("gpu_assets_missing")


def verify_assets(device: str, record: dict) -> None:
    """The first `size` bytes of the partition are the pinned SquashFS image, or nothing is mounted."""
    digest, remaining = hashlib.sha256(), record["size"]
    try:
        fd = os.open(device, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        fail("gpu_assets_missing")
    try:
        while remaining:
            try:
                chunk = os.read(fd, min(remaining, 1024 * 1024))
            except OSError:
                chunk = b""
            if not chunk:
                fail("gpu_assets_missing")  # Shorter than the image: not this carrier's partition.
            digest.update(chunk)
            remaining -= len(chunk)
    finally:
        os.close(fd)
    if digest.hexdigest() != record["sha256"]:
        fail("gpu_assets_digest_mismatch")


def pci_devices(sysfs: str = "/sys/bus/pci/devices") -> list[str]:
    """NVIDIA display-class functions on the PCI bus (VGA and 3D controllers), by address."""
    found = []
    try:
        names = sorted(os.listdir(sysfs))
    except OSError:
        return found
    for name in names:
        try:
            vendor = Path(sysfs, name, "vendor").read_text().strip().lower()
            kind = Path(sysfs, name, "class").read_text().strip().lower()
        except OSError:
            continue
        if vendor == PCI_VENDOR and kind.startswith("0x03"):
            found.append(name)
    return found


def loaded_version(path: str = "/sys/module/nvidia/version") -> str:
    try:
        return Path(path).read_text().strip()[:64]
    except OSError:
        return ""


def driver_minors(directory: str = "/proc/driver/nvidia/gpus") -> list[int]:
    """`Device Minor` of every device the loaded driver has claimed, ascending."""
    minors = []
    try:
        names = sorted(os.listdir(directory))
    except OSError:
        return minors
    for name in names:
        try:
            text = Path(directory, name, "information").read_text(errors="replace")[:8192]
        except OSError:
            fail("gpu_device_identity")
        found = re.search(r"(?m)^Device Minor:\s*([0-9]{1,3})\s*$", text)
        if found is None or not 0 <= int(found[1]) < 255 or int(found[1]) in minors:
            fail("gpu_device_identity")
        minors.append(int(found[1]))
    return sorted(minors)


def listed_devices(path: str = "/proc/devices") -> str:
    try:
        return Path(path).read_text(errors="replace")[:65536]
    except OSError:
        fail("gpu_device_major")


def device_majors(text: str) -> tuple[int, int]:
    """Majors of the driver's control/device nodes and of UVM, as `/proc/devices` lists them."""
    majors = {}
    for line in text.split("Block devices:")[0].splitlines():
        fields = line.split()
        if len(fields) == 2 and fields[0].isdigit():
            majors.setdefault(fields[1], int(fields[0]))
    # 535 registers `nvidia-frontend`, later branches `nvidia`; either is the kernel's own word.
    control = majors.get("nvidia-frontend", majors.get("nvidia"))
    unified = majors.get("nvidia-uvm")
    if control is None or unified is None or not 0 < control < 4096 or not 0 < unified < 4096:
        fail("gpu_device_major")
    return control, unified


def device_nodes(control: int, unified: int, minors: list[int]) -> dict[str, tuple[int, int]]:
    nodes = {"nvidiactl": (control, 255), "nvidia-uvm": (unified, 0), "nvidia-uvm-tools": (unified, 1)}
    for minor in minors:
        nodes[f"nvidia{minor}"] = (control, minor)
    return nodes


def make_nodes(nodes: dict[str, tuple[int, int]], directory: str = guest.DEV) -> None:
    """Character devices with exactly these numbers, usable by every user of the instance.

    A node that exists with other numbers, or something else under the name, is refused rather
    than replaced. The mode is 0666, as the driver's own tools create them: the workload may run
    as any user of the image, and the VM is the boundary.
    """
    for name, (major, minor) in sorted(nodes.items()):
        path = os.path.join(directory, name)
        try:
            if not os.path.lexists(path):
                os.mknod(path, stat.S_IFCHR | 0o666, os.makedev(major, minor))
            node = os.lstat(path)
            if not stat.S_ISCHR(node.st_mode) or (os.major(node.st_rdev), os.minor(node.st_rdev)) != (major, minor):
                fail("gpu_device_identity")
            os.chmod(path, 0o666)  # mknod obeys the umask.
            if stat.S_IMODE(os.lstat(path).st_mode) != 0o666:
                fail("gpu_device_identity")
        except OSError:
            fail("gpu_device_identity")


def parse_smi(output: str, request: dict) -> list[str]:
    """`index, uuid, driver_version` rows of the driver's own tool, compared with the request."""
    rows = [[part.strip() for part in line.split(",")] for line in output.splitlines() if line.strip()]
    if len(rows) > MAX_DEVICES or any(
        len(row) != 3 or not row[0].isdigit() or not _UUID.fullmatch(row[1]) for row in rows
    ):
        fail("gpu_smi_output")
    if len(rows) != request["device_count"]:
        fail("gpu_device_count_mismatch")
    if any(row[2] != request["driver_version"] for row in rows):
        fail("gpu_driver_version_mismatch")
    if len({row[1] for row in rows}) != len(rows) or sorted(int(row[0]) for row in rows) != list(range(len(rows))):
        fail("gpu_smi_output")
    return [row[1] for row in rows]


def smi(*arguments: str) -> list[str]:
    """The driver's tool, run with the carrier's loader and C library and the driver's libraries."""
    root = MOUNT + "/" + DRIVER_ROOT
    return [
        CARRIER_LOADER,
        "--library-path",
        CARRIER_LIBRARIES + ":" + root + "/lib",
        root + "/bin/" + TOOL,
        *arguments,
    ]


def appended(value: str, entry: str) -> str:
    """`entry` at the end of a colon-separated search path that does not have it yet."""
    if entry in value.split(":"):
        return value
    return value + ":" + entry if value else entry


def workload_environment(env: dict[str, str]) -> dict[str, str]:
    """The image's environment with the driver directories searched last.

    Last, so that a program or library of the image with the same name wins. An image that
    already names them (NVIDIA's CUDA images do) is left as it is.
    """
    result = dict(env)
    result["PATH"] = appended(result.get("PATH") or DEFAULT_PATH, TARGET + "/bin")
    result["LD_LIBRARY_PATH"] = appended(result.get("LD_LIBRARY_PATH", ""), TARGET + "/lib")
    return result


def _directory(parent: int, name: str, *, create: bool) -> int | None:
    """An open real directory `name` in `parent`; a link or another kind of file is refused."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        return os.open(name, flags, dir_fd=parent)
    except FileNotFoundError:
        if not create:
            return None
    except OSError:
        fail("gpu_unsafe_mountpoint")
    try:
        os.mkdir(name, 0o755, dir_fd=parent)
        return os.open(name, flags, dir_fd=parent)
    except OSError:
        fail("gpu_unsafe_mountpoint")


def _walk(root: str, names: tuple[str, ...], *, create: bool) -> int | None:
    """Open `root/names...` one real directory at a time. None: a part is absent and `create` is off."""
    try:
        current = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError:
        fail("gpu_unsafe_mountpoint")
    for name in names:
        try:
            following = _directory(current, name, create=create)
        finally:
            os.close(current)
        if following is None:
            return None
        current = following
    return current


def mountpoint(root: str) -> str:
    """`<root>/usr/local/nvidia` as an empty real directory of the composed root, made if absent.

    Before the root switch an absolute link in the image would resolve against the initramfs, so
    every part is opened without following links. Files that an image keeps there would be
    hidden by the mount: that is refused, not done.
    """
    fd = _walk(root, tuple(DRIVER_ROOT.split("/")), create=True)
    try:
        if os.listdir(fd):
            fail("gpu_mountpoint_occupied")
    finally:
        os.close(fd)
    return os.path.join(root, DRIVER_ROOT)


def link_tool(root: str) -> str:
    """`/usr/local/bin/nvidia-smi` in the upper layer, unless the image has that name already."""
    target = TARGET + "/bin/" + TOOL
    fd = _walk(root, TOOL_LINK, create=True)
    try:
        try:
            if os.readlink(TOOL, dir_fd=fd) == target:
                return "present"
            return "kept"
        except FileNotFoundError:
            os.symlink(target, TOOL, dir_fd=fd)
            return "made"
        except OSError:
            return "kept"  # The image's own file of that name.
    finally:
        os.close(fd)


def configure_libraries(root: str) -> bool:
    """Name the driver's library directory for the image's `ldconfig`. False: the image has none."""
    fd = _walk(root, ("etc", "ld.so.conf.d"), create=False)
    if fd is None:
        return False
    try:
        guest.replace_file_at(fd, LIBRARY_CONFIGURATION, (TARGET + "/lib\n").encode())
    finally:
        os.close(fd)
    return True


def refresh_library_cache(run=subprocess.run, tools=LDCONFIG) -> str:
    """Run the image's own `ldconfig` in the composed root: `1`, `0` (it failed) or `-` (absent).

    The cache is how a process that did not inherit the workload's environment finds the driver
    libraries: an SSH session, a `su` to another user. An image without `ldconfig` (musl, or no
    C library tools) keeps only the environment entries; the console says which.
    """
    for tool in tools:
        try:
            info = os.stat(tool)
        except OSError:
            continue
        if not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o111:
            continue
        try:
            done = run(
                [tool],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env={"PATH": DEFAULT_PATH, "LC_ALL": "C"},
                timeout=120,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return "0"
        return "1" if done.returncode == 0 else "0"
    return "-"


class GpuRuntime(guest.Runtime):
    """The CPU boot sequence with the two GPU steps. Without `gpu` in the spec it is the CPU boot."""

    def __init__(self, *arguments, assets: str = ASSETS_FILE, **options):
        super().__init__(*arguments, **options)
        self.assets = assets
        self.gpu: dict | None = None

    def identify(self) -> None:
        super().identify()
        # The spec is known from here, on a first boot and on a reboot. Before the volume is
        # grown and before any layer is fetched: a GPU that is not there costs no download.
        self.accelerate()

    def compose(self, mounts: list[str]) -> tuple[int, int]:
        identity = super().compose(mounts)
        if self.gpu is not None:
            self.expose(guest.NEWROOT)
        return identity

    def _tool(self, *arguments: str, timeout: float, code: str) -> str:
        try:
            return self.run(smi(*arguments), timeout=timeout)
        except BootError:
            fail(code)

    def accelerate(self) -> None:
        request = self.spec.get("gpu")
        if request is None:
            return
        self.stage = "gpu"
        validate_gpu(request)
        assets = load_assets(self.assets)
        if os.uname().release != assets["kernel_release"]:
            fail("gpu_kernel_mismatch")
        if request["driver_version"] != assets["driver_version"]:
            fail("gpu_driver_version_mismatch")
        device = assets_device(self.device, assets["partition"])
        verify_assets(device, assets["assets"])
        precedent._mkdir(MOUNT)
        flags = precedent.MS_RDONLY | precedent.MS_NOSUID | precedent.MS_NODEV
        self.syscalls.mount(device, MOUNT, "squashfs", flags)
        precedent._mount_entry(MOUNT, "squashfs", ro=True)
        guest.console("gpu-assets", device=device, bytes=assets["assets"]["size"], verified=1)
        # The driver's tool must run with the carrier's own C library before anything depends on it.
        self._tool("-h", timeout=60, code="gpu_tool_unusable")
        found = pci_devices()
        guest.console("gpu-request", count=request["device_count"], driver=request["driver_version"], pci=len(found))
        for module in MODULES:
            try:
                self.run(["/sbin/modprobe", "-d", MOUNT, module], timeout=300)
            except BootError:
                guest.console("gpu-module", name=module, loaded=0, pci=len(found))
                # Without a device the driver refuses to initialise: that is the flavor's or the
                # host's doing. With one, the module itself is the failure.
                fail("gpu_device_absent" if not found else "gpu_module_load_failed")
            guest.console("gpu-module", name=module, loaded=1)
        if loaded_version() != request["driver_version"]:
            fail("gpu_driver_version_mismatch")
        minors = driver_minors()
        if len(found) != request["device_count"] or len(minors) != request["device_count"]:
            fail("gpu_device_count_mismatch")
        make_nodes(device_nodes(*device_majors(listed_devices()), minors))
        query = ("--query-gpu=index,uuid,driver_version", "--format=csv,noheader,nounits")
        identities = parse_smi(self._tool(*query, timeout=180, code="gpu_smi_failed"), request)
        try:
            # Keeps the devices initialised between processes. Refused or unknown: only slower starts.
            self.run(smi("-pm", "1"), timeout=60)
            persistent = 1
        except BootError:
            persistent = 0
        self.gpu = {"driver_version": request["driver_version"], "devices": identities}
        guest.console(
            "gpu",
            ready=1,
            count=len(identities),
            driver=request["driver_version"],
            kernel=assets["kernel_release"],
            persistence=persistent,
        )

    def expose(self, root: str) -> None:
        """Bind the driver's directory read-only into the composed root, before the switch."""
        self.stage = "expose_gpu"
        target = mountpoint(root)
        self.syscalls.mount(MOUNT + "/" + DRIVER_ROOT, target, flags=precedent.MS_BIND)
        flags = precedent.MS_BIND | precedent.MS_REMOUNT | precedent.MS_RDONLY
        self.syscalls.mount(None, target, flags=flags | precedent.MS_NOSUID | precedent.MS_NODEV)
        precedent._mount_entry(target, ro=True)
        # The two files in the upper layer are conveniences for processes that do not inherit the
        # workload's environment. Neither a full or read-only volume on a reboot nor a link where
        # the image or the user keeps `/usr/local/bin` or `/etc/ld.so.conf.d` stops the instance:
        # the driver directory is mounted and the workload's environment names it.
        try:
            link = link_tool(root)
        except (OSError, BootError):
            link = "failed"
        try:
            configured = int(configure_libraries(root))
        except (OSError, BootError):
            configured = 0
        guest.console("gpu-root", target=TARGET, readonly=1, link=link, configuration=configured)


def prepare(runtime, supervisor, *, refresh=refresh_library_cache):
    """The supervisor of the instance; with a GPU, the image's library cache and environment first."""
    if getattr(runtime, "gpu", None) is None:
        return supervisor.Supervisor.for_runtime(runtime, console=guest.console, log=guest.WORKLOAD_LOG)
    guest.console("gpu-libraries", cache=refresh(), path=TARGET + "/lib")
    value = supervisor.Supervisor.for_runtime(runtime, console=guest.console, log=guest.WORKLOAD_LOG)
    value.env = workload_environment(value.env)
    return value


def install() -> None:
    """Teach the CPU carrier's boot module the `gpu` key and the GPU boot sequence. Idempotent.

    The module's source file is not changed: these are its module-level names, rebound in this
    process only. `validate_spec` reads `SPEC_OPTIONAL`, `retained_spec` reads `RETAINED_KEYS`
    and `start` constructs `Runtime` at call time.
    """
    if _INSTALLED:
        return
    plain = guest.validate_spec
    _INSTALLED.update(
        validate_spec=plain, SPEC_OPTIONAL=guest.SPEC_OPTIONAL, RETAINED_KEYS=guest.RETAINED_KEYS, Runtime=guest.Runtime
    )

    def validate_spec(spec, *, retained: bool = False) -> dict:
        spec = plain(spec, retained=retained)
        if "gpu" in spec:
            validate_gpu(spec["gpu"])
        return spec

    guest.SPEC_OPTIONAL = guest.SPEC_OPTIONAL | {"gpu"}
    guest.RETAINED_KEYS = guest.RETAINED_KEYS | {"gpu"}
    guest.validate_spec = validate_spec
    guest.Runtime = GpuRuntime


def uninstall() -> None:
    """Undo `install`. For tests that share a process with the CPU carrier's tests."""
    for name, value in _INSTALLED.items():
        setattr(guest, name, value)
    _INSTALLED.clear()


def main() -> int:
    if precedent._runtime_identity() != ("linux", 0, 1):
        print("palimpsest oci-root init refused: Linux root initramfs PID 1 required", file=sys.stderr)
        return 1
    try:
        install()
        runtime, ssh, supervisor = guest.start()
    except BaseException as error:
        # As in the CPU carrier: PID 1 must not exit, whatever fails before the guarded life.
        try:
            guest.console("failed", stage="startup", code=guest.failure_code(error), **guest.failure_origin(error))
        except BaseException:
            pass
        precedent.retain_pid1()
        return 1
    return guest.lifecycle(
        runtime,
        prepare=lambda runtime: prepare(runtime, supervisor),
        start_ssh=lambda runtime: ssh.start(runtime.keys, console=guest.console),
        supervise=lambda value: value.run(),
        power_off=supervisor.power_off,
        hold=lambda: supervisor.hold(console=guest.console, quiesce=runtime.quiesce),
    )


if __name__ == "__main__":
    raise SystemExit(main())
