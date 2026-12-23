"""Offline checks of the GPU carrier's PID 1 extension: validators, the driver partition check, the
device arithmetic, the composed-root paths and the order of effects with injected syscalls. No
module is loaded, no device exists and nothing is mounted here: whether a GPU computes is unproven.
"""

import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from types import SimpleNamespace

import pytest
from test_hub_instance_carrier import make_tree
from test_hub_instance_root import code, document, spec

from palimpsest_local import hub_instance_carrier as carrier
from palimpsest_local import hub_instance_gpu as gpu
from palimpsest_local import hub_instance_root as init
from palimpsest_local import nova_ceph_boot as precedent

DRIVER = "535.309.01"
KERNEL = "6.8.0-134-generic"
REQUEST = {"driver_version": DRIVER, "device_count": 1}
UUID_A = "GPU-11111111-2222-3333-4444-555555555555"
UUID_B = "GPU-aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
DEVICES_535 = "Character devices:\n  1 mem\n195 nvidia-frontend\n236 nvidia-uvm\n\nBlock devices:\n  8 sd\n195 nvidia\n"


@pytest.fixture
def installed():
    gpu.install()
    try:
        yield
    finally:
        gpu.uninstall()


def assets(data=b"hsqs" + b"driver" * 2000, **changes):
    return {
        "schema": gpu.ASSETS_SCHEMA,
        "driver_version": DRIVER,
        "kernel_release": KERNEL,
        "partition": 2,
        "assets": {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)},
        **changes,
    }


# --- the spec -------------------------------------------------------------------------------------


def test_the_cpu_carrier_refuses_a_gpu_request_and_the_gpu_carrier_validates_it(installed):
    gpu.uninstall()
    # Without this module (the CPU carrier) the key is an unknown field: never silently ignored.
    assert code(init.validate_spec, spec(gpu=REQUEST)) == "spec_fields"
    assert "gpu" not in init.retained_spec(spec(gpu=REQUEST))
    gpu.install()
    assert init.validate_spec(spec(gpu=REQUEST))["gpu"] == REQUEST
    assert init.validate_bootstrap(document(spec=spec(gpu=REQUEST)), now=0)["gpu"] == REQUEST
    # Kept for a reboot, without the capability; the retained copy validates too.
    retained = init.retained_spec(spec(gpu=REQUEST))
    assert retained["gpu"] == REQUEST and "capability" not in retained
    assert init.validate_spec(retained, retained=True) == retained
    # A spec without the key is what it was.
    assert init.validate_spec(spec()) == spec() and "gpu" not in init.retained_spec(spec())
    gpu.install()  # Idempotent: a second call must not wrap the wrapper.
    gpu.uninstall()
    assert code(init.validate_spec, spec(gpu=REQUEST)) == "spec_fields" and init.Runtime is not gpu.GpuRuntime


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"driver_version": DRIVER},
        {**REQUEST, "pci_alias": "rtx:1"},  # The Hub's stored qualification is not the guest's input.
        {**REQUEST, "driver_version": "535"},
        {**REQUEST, "driver_version": "535.309.01; rm"},
        {**REQUEST, "driver_version": 535},
        {**REQUEST, "device_count": 0},
        {**REQUEST, "device_count": 17},
        {**REQUEST, "device_count": True},
        {**REQUEST, "device_count": "1"},
    ],
)
def test_a_malformed_gpu_request_is_refused_with_one_code(installed, value):
    assert code(init.validate_spec, spec(gpu=value)) == "gpu_spec"


def test_every_gpu_failure_code_is_a_fixed_bounded_word():
    assert len(set(gpu.GPU_CODES)) == len(gpu.GPU_CODES)
    assert all(name.startswith("gpu_") and name.isascii() and len(name) <= 40 for name in gpu.GPU_CODES)
    with open(gpu.__file__) as stream:
        used = set(re.findall(r'"(gpu_[a-z_]+)"', stream.read()))
    assert used == set(gpu.GPU_CODES)  # No code that is not listed, and none listed that is not used.


# --- the driver partition -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"schema": "x"},
        {"driver_version": "latest"},
        {"kernel_release": "../x"},
        {"partition": 0},
        {"partition": "2"},
        {"assets": {"sha256": "0" * 63, "size": 4096}},
        {"assets": {"sha256": "0" * 64, "size": 1}},
        {"assets": {"sha256": "0" * 64}},
        {"extra": 1},
    ],
)
def test_the_assets_record_is_refused_rather_than_partly_used(tmp_path, change):
    assert gpu.validate_assets(assets()) == assets()
    assert code(gpu.validate_assets, assets(**change)) == "gpu_assets_manifest"
    path = tmp_path / "gpu.json"
    path.write_text(json.dumps(assets(**change)))
    assert code(gpu.load_assets, str(path)) == "gpu_assets_manifest"


def test_the_assets_record_is_read_from_a_regular_file_only(tmp_path):
    path = tmp_path / "gpu.json"
    path.write_text(json.dumps(assets()))
    assert gpu.load_assets(str(path)) == assets()
    assert code(gpu.load_assets, str(tmp_path / "absent.json")) == "gpu_assets_manifest"
    (tmp_path / "link.json").symlink_to(path)
    assert code(gpu.load_assets, str(tmp_path / "link.json")) == "gpu_assets_manifest"
    path.write_text("{not json")
    assert code(gpu.load_assets, str(path)) == "gpu_assets_manifest"


def block_devices(tmp_path, disk="vda", partitions=(1, 2, 3)):
    """A sysfs block tree as the kernel lays it out: partitions are directories of their disk."""
    sysfs = tmp_path / "class/block"
    devices = tmp_path / "devices"
    (devices / disk).mkdir(parents=True)
    sysfs.mkdir(parents=True)
    (sysfs / disk).symlink_to(devices / disk)
    for number in partitions:
        name = f"{disk}{number}" if not disk[-1].isdigit() else f"{disk}p{number}"
        (devices / disk / name).mkdir()
        (devices / disk / name / "partition").write_text(f"{number}\n")
        (sysfs / name).symlink_to(devices / disk / name)
    (devices / disk / "queue").mkdir()  # Not a partition.
    return str(sysfs)


def test_the_driver_partition_is_the_numbered_partition_of_the_state_disk(tmp_path):
    sysfs = block_devices(tmp_path)
    assert gpu.assets_device("/dev/vda3", 2, sysfs) == "/dev/vda2"
    other = block_devices(tmp_path / "scsi", "sda")
    assert gpu.assets_device("/dev/sda3", 2, other) == "/dev/sda2"
    nvme = block_devices(tmp_path / "nvme", "nvme0n1")
    assert gpu.assets_device("/dev/nvme0n1p3", 2, nvme) == "/dev/nvme0n1p2"
    # A CPU carrier's layout (state is partition 2) or a disk without that partition: no driver.
    assert code(gpu.assets_device, "/dev/vda2", 2, sysfs) == "gpu_assets_missing"
    bare = block_devices(tmp_path / "bare", "vda", partitions=(1, 3))
    assert code(gpu.assets_device, "/dev/vda3", 2, bare) == "gpu_assets_missing"


def test_the_driver_partition_must_hash_to_the_pinned_image_before_it_is_mounted(tmp_path):
    data = b"hsqs" + os.urandom(3 * 1024 * 1024)
    record = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    device = tmp_path / "vda2"
    device.write_bytes(data + b"\0" * 4096)  # The partition is padded to a whole MiB.
    gpu.verify_assets(str(device), record)
    flipped = bytearray(data)
    flipped[len(data) // 2] ^= 1
    device.write_bytes(bytes(flipped) + b"\0" * 4096)
    assert code(gpu.verify_assets, str(device), record) == "gpu_assets_digest_mismatch"
    device.write_bytes(data[:-1])
    assert code(gpu.verify_assets, str(device), record) == "gpu_assets_missing"
    assert code(gpu.verify_assets, str(tmp_path / "absent"), record) == "gpu_assets_missing"
    (tmp_path / "link").symlink_to(device)
    assert code(gpu.verify_assets, str(tmp_path / "link"), record) == "gpu_assets_missing"


# --- devices --------------------------------------------------------------------------------------


def pci(tmp_path, devices):
    for name, (vendor, kind) in devices.items():
        (tmp_path / name).mkdir(parents=True)
        (tmp_path / name / "vendor").write_text(vendor + "\n")
        (tmp_path / name / "class").write_text(kind + "\n")
    return str(tmp_path)


def test_only_nvidia_display_functions_count_as_gpus(tmp_path):
    bus = pci(
        tmp_path,
        {
            "0000:00:05.0": ("0x10de", "0x030000"),  # VGA controller (GTX 1080 Ti, RTX 3060)
            "0000:00:05.1": ("0x10de", "0x040300"),  # its HDMI audio function
            "0000:00:06.0": ("0x10DE", "0x030200"),  # 3D controller
            "0000:00:02.0": ("0x1af4", "0x030000"),  # another vendor's display
            "0000:00:03.0": ("0x1af4", "0x020000"),
        },
    )
    assert gpu.pci_devices(bus) == ["0000:00:05.0", "0000:00:06.0"]
    assert gpu.pci_devices(str(tmp_path / "absent")) == []


def test_device_numbers_come_from_the_kernel_not_from_constants(tmp_path):
    assert gpu.device_majors(DEVICES_535) == (195, 236)
    # Later branches register `nvidia`; the block-device section is not consulted.
    assert gpu.device_majors("Character devices:\n511 nvidia\n510 nvidia-uvm\n\nBlock devices:\n") == (511, 510)
    assert code(gpu.device_majors, "Character devices:\n195 nvidia-frontend\n") == "gpu_device_major"
    only_block = "Character devices:\n236 nvidia-uvm\n\nBlock devices:\n195 nvidia\n"
    assert code(gpu.device_majors, only_block) == "gpu_device_major"
    assert code(gpu.listed_devices, str(tmp_path / "absent")) == "gpu_device_major"
    assert gpu.device_nodes(195, 236, [0, 1]) == {
        "nvidiactl": (195, 255),
        "nvidia-uvm": (236, 0),
        "nvidia-uvm-tools": (236, 1),
        "nvidia0": (195, 0),
        "nvidia1": (195, 1),
    }


def test_the_minors_are_those_the_loaded_driver_reports(tmp_path):
    for address, minor in (("0000:00:05.0", 1), ("0000:00:06.0", 0)):
        (tmp_path / address).mkdir()
        (tmp_path / address / "information").write_text(
            f"Model: \t\t GeForce GTX 1080 Ti\nIRQ:   \t\t 11\nGPU UUID: \t {UUID_A}\nDevice Minor: \t {minor}\n"
        )
    assert gpu.driver_minors(str(tmp_path)) == [0, 1]
    assert gpu.driver_minors(str(tmp_path / "absent")) == []  # The driver claimed nothing.
    (tmp_path / "0000:00:07.0").mkdir()
    (tmp_path / "0000:00:07.0/information").write_text("Device Minor: \t 1\n")
    assert code(gpu.driver_minors, str(tmp_path)) == "gpu_device_identity"  # The same minor twice.
    (tmp_path / "0000:00:07.0/information").write_text("Model: x\n")
    assert code(gpu.driver_minors, str(tmp_path)) == "gpu_device_identity"


def test_device_nodes_get_exact_numbers_and_are_usable_by_every_user(tmp_path, monkeypatch):
    made, modes = {}, {}

    def mknod(path, mode, device):
        made[path] = (mode, os.major(device), os.minor(device))
        modes[path] = stat.S_IMODE(mode) & ~0o022  # A umask that takes the write bits away.

    def lstat(path):
        mode, major, minor = made[path]
        return SimpleNamespace(st_mode=stat.S_IFMT(mode) | modes[path], st_rdev=os.makedev(major, minor))

    monkeypatch.setattr(gpu.os, "mknod", mknod)
    monkeypatch.setattr(gpu.os, "lstat", lstat)
    monkeypatch.setattr(gpu.os, "chmod", lambda path, mode: modes.__setitem__(path, mode))
    monkeypatch.setattr(gpu.os.path, "lexists", lambda path: path in made)
    nodes = gpu.device_nodes(195, 236, [0])
    gpu.make_nodes(nodes, str(tmp_path))
    assert {os.path.basename(path): numbers[1:] for path, numbers in made.items()} == nodes
    assert all(stat.S_ISCHR(mode) for mode, _, _ in made.values()) and set(modes.values()) == {0o666}
    # A node that is already there with other numbers is refused, never replaced.
    made[str(tmp_path / "nvidia0")] = (stat.S_IFCHR | 0o666, 195, 7)
    assert code(gpu.make_nodes, nodes, str(tmp_path)) == "gpu_device_identity"
    made[str(tmp_path / "nvidia0")] = (stat.S_IFREG | 0o666, 195, 0)
    assert code(gpu.make_nodes, nodes, str(tmp_path)) == "gpu_device_identity"


def test_the_drivers_own_tool_must_confirm_the_version_and_the_exact_count():
    one = f"0, {UUID_A}, {DRIVER}\n"
    assert gpu.parse_smi(one, REQUEST) == [UUID_A]
    two = one + f"1, {UUID_B}, {DRIVER}\n"
    assert gpu.parse_smi(two, {**REQUEST, "device_count": 2}) == [UUID_A, UUID_B]
    assert code(gpu.parse_smi, two, REQUEST) == "gpu_device_count_mismatch"
    assert code(gpu.parse_smi, one, {**REQUEST, "device_count": 2}) == "gpu_device_count_mismatch"
    assert code(gpu.parse_smi, "", REQUEST) == "gpu_device_count_mismatch"
    assert code(gpu.parse_smi, f"0, {UUID_A}, 535.288.01\n", REQUEST) == "gpu_driver_version_mismatch"
    for output in (
        "No devices were found\n",
        f"0, {UUID_A}\n",
        f"0, not-a-uuid, {DRIVER}\n",
        f"x, {UUID_A}, {DRIVER}\n",
        f"0, {UUID_A}, {DRIVER}\n" * 17,
    ):
        assert code(gpu.parse_smi, output, REQUEST) == "gpu_smi_output", output
    same = one + f"1, {UUID_A}, {DRIVER}\n"
    assert code(gpu.parse_smi, same, {**REQUEST, "device_count": 2}) == "gpu_smi_output"
    # The tool runs with the carrier's loader and C library first, the driver's libraries after.
    argv = gpu.smi("-h")
    assert argv[0] == gpu.CARRIER_LOADER and argv[1] == "--library-path" and argv[-1] == "-h"
    assert argv[2] == "/usr/lib/x86_64-linux-gnu:/.palimpsest/gpu/usr/local/nvidia/lib"
    assert argv[3] == "/.palimpsest/gpu/usr/local/nvidia/bin/nvidia-smi"


# --- the composed root ----------------------------------------------------------------------------


def test_the_workload_environment_searches_the_driver_last_and_keeps_the_images_entries():
    plain = gpu.workload_environment({"PATH": "/app/bin:/usr/bin", "HOME": "/"})
    assert plain["PATH"] == "/app/bin:/usr/bin:/usr/local/nvidia/bin" and plain["HOME"] == "/"
    assert plain["LD_LIBRARY_PATH"] == "/usr/local/nvidia/lib"
    own = gpu.workload_environment({"PATH": "/usr/bin", "LD_LIBRARY_PATH": "/opt/conda/lib"})
    assert own["LD_LIBRARY_PATH"] == "/opt/conda/lib:/usr/local/nvidia/lib"  # The image's directory wins.
    # NVIDIA's own CUDA images name the directories already: nothing is added twice or reordered.
    nvidia = {
        "PATH": "/usr/local/nvidia/bin:/usr/local/cuda/bin:/usr/bin",
        "LD_LIBRARY_PATH": "/usr/local/nvidia/lib:/usr/local/nvidia/lib64",
    }
    assert gpu.workload_environment(nvidia) == nvidia
    assert gpu.workload_environment({})["PATH"].endswith(":/bin:/usr/local/nvidia/bin")
    source = {"PATH": "/usr/bin"}
    gpu.workload_environment(source)
    assert source == {"PATH": "/usr/bin"}  # The supervisor's dictionary is not changed in place.


def test_the_mount_point_is_made_in_the_root_without_following_a_link_of_the_image(tmp_path):
    root = tmp_path / "newroot"
    root.mkdir()
    assert gpu.mountpoint(str(root)) == str(root / "usr/local/nvidia")
    assert (root / "usr/local/nvidia").is_dir() and not os.listdir(root / "usr/local/nvidia")
    assert gpu.mountpoint(str(root)) == str(root / "usr/local/nvidia")  # A reboot finds it again.
    # Files an image keeps there would be hidden by the mount.
    (root / "usr/local/nvidia/lib").mkdir()
    assert code(gpu.mountpoint, str(root)) == "gpu_mountpoint_occupied"
    # Before the switch an absolute link resolves against the initramfs: never followed.
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ("usr", "usr/local", "usr/local/nvidia"):
        linked = tmp_path / ("root-" + name.replace("/", "-"))
        (linked / name).parent.mkdir(parents=True)
        (linked / name).symlink_to(outside)
        assert code(gpu.mountpoint, str(linked)) == "gpu_unsafe_mountpoint", name
    assert os.listdir(outside) == []
    filed = tmp_path / "root-file"
    (filed / "usr").mkdir(parents=True)
    (filed / "usr/local").write_text("a file")
    assert code(gpu.mountpoint, str(filed)) == "gpu_unsafe_mountpoint"


def test_the_tool_link_and_the_library_configuration_go_to_the_upper_and_replace_nothing(tmp_path):
    root = tmp_path / "newroot"
    (root / "etc/ld.so.conf.d").mkdir(parents=True)
    assert gpu.link_tool(str(root)) == "made"
    assert os.readlink(root / "usr/local/bin/nvidia-smi") == "/usr/local/nvidia/bin/nvidia-smi"
    assert gpu.link_tool(str(root)) == "present"
    # The image's own program of that name, or its own link, stays.
    os.unlink(root / "usr/local/bin/nvidia-smi")
    (root / "usr/local/bin/nvidia-smi").write_text("#!/bin/sh\n")
    assert gpu.link_tool(str(root)) == "kept" and (root / "usr/local/bin/nvidia-smi").read_text() == "#!/bin/sh\n"
    os.unlink(root / "usr/local/bin/nvidia-smi")
    (root / "usr/local/bin/nvidia-smi").symlink_to("/opt/other")
    assert gpu.link_tool(str(root)) == "kept" and os.readlink(root / "usr/local/bin/nvidia-smi") == "/opt/other"
    assert gpu.configure_libraries(str(root)) is True
    configuration = root / "etc/ld.so.conf.d" / gpu.LIBRARY_CONFIGURATION
    assert configuration.read_text() == "/usr/local/nvidia/lib\n"
    assert stat.S_IMODE(configuration.stat().st_mode) == 0o644
    # A link at the name is replaced, never written through.
    victim = tmp_path / "victim"
    victim.write_text("untouched")
    configuration.unlink()
    configuration.symlink_to(victim)
    assert gpu.configure_libraries(str(root)) is True
    assert victim.read_text() == "untouched" and not configuration.is_symlink()
    # An image without that directory (musl) gets no file and no directory.
    bare = tmp_path / "bare"
    (bare / "etc").mkdir(parents=True)
    assert gpu.configure_libraries(str(bare)) is False and os.listdir(bare / "etc") == []
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / "etc").symlink_to(root / "etc")
    assert code(gpu.configure_libraries, str(linked)) == "gpu_unsafe_mountpoint"


def test_the_images_own_ldconfig_rebuilds_the_cache_and_its_absence_is_said(tmp_path):
    tool = tmp_path / "ldconfig"
    tool.write_text("#!/bin/sh\n")
    calls = []

    def run(argv, **options):
        calls.append((argv, options))
        return SimpleNamespace(returncode=0)

    assert gpu.refresh_library_cache(run, (str(tmp_path / "absent"), str(tool))) == "-"  # Not executable.
    os.chmod(tool, 0o755)
    assert gpu.refresh_library_cache(run, (str(tmp_path / "absent"), str(tool))) == "1"
    argv, options = calls[0]
    assert argv == [str(tool)] and options["timeout"] == 120 and "LD_LIBRARY_PATH" not in options["env"]
    assert options["stdout"] == subprocess.DEVNULL and options["stderr"] == subprocess.DEVNULL
    assert gpu.refresh_library_cache(lambda argv, **options: SimpleNamespace(returncode=1), (str(tool),)) == "0"

    def hang(argv, **options):
        raise subprocess.TimeoutExpired(argv, options["timeout"])

    assert gpu.refresh_library_cache(hang, (str(tool),)) == "0"
    assert gpu.refresh_library_cache(run, (str(tmp_path),)) == "-"  # A directory is not a tool.


# --- the boot sequence ----------------------------------------------------------------------------


class Kernel:
    """Records mounts and helper runs; `fail_on` makes one helper fail like a non-zero exit."""

    def __init__(self):
        self.mounts, self.runs, self.fail_on = [], [], ()
        self.smi = f"0, {UUID_A}, {DRIVER}\n"

    def mount(self, source, target, filesystem=None, flags=0, options=None):
        self.mounts.append((source, target, filesystem, flags))

    def run(self, argv, *, timeout=30, data=None, accept=(0,)):
        self.runs.append(list(argv))
        if any(marker in argv for marker in self.fail_on):
            precedent.fail("command_failed")
        if "--query-gpu=index,uuid,driver_version" in argv:
            return self.smi
        return ""


@pytest.fixture
def machine(monkeypatch, tmp_path):
    """A GpuRuntime whose kernel-facing reads are stand-ins for one healthy GPU."""
    kernel = Kernel()
    runtime = gpu.GpuRuntime(syscalls=kernel, run=kernel.run, assets=str(tmp_path / "gpu.json"))
    (tmp_path / "gpu.json").write_text(json.dumps(assets()))
    runtime.spec = spec(gpu=dict(REQUEST))
    runtime.device = "/dev/vda3"
    state = SimpleNamespace(pci=["0000:00:05.0"], version=DRIVER, minors=[0], nodes=None, verified=[], lines=[])
    monkeypatch.setattr(gpu.os, "uname", lambda: SimpleNamespace(release=KERNEL))
    monkeypatch.setattr(gpu, "assets_device", lambda device, number: f"/dev/vda{number}")
    monkeypatch.setattr(gpu, "verify_assets", lambda device, record: state.verified.append((device, record)))
    monkeypatch.setattr(gpu, "pci_devices", lambda: list(state.pci))
    monkeypatch.setattr(gpu, "loaded_version", lambda: state.version)
    monkeypatch.setattr(gpu, "driver_minors", lambda: list(state.minors))
    monkeypatch.setattr(gpu, "listed_devices", lambda: DEVICES_535)
    monkeypatch.setattr(gpu, "make_nodes", lambda nodes: setattr(state, "nodes", nodes))
    monkeypatch.setattr(precedent, "_mkdir", lambda path: None)
    monkeypatch.setattr(precedent, "_mount_entry", lambda path, filesystem=None, ro=False: {"fstype": filesystem})
    monkeypatch.setattr(init, "console", lambda event, **fields: state.lines.append((event, fields)))
    runtime.kernel, runtime.state = kernel, state
    return runtime


def test_without_a_gpu_request_the_gpu_carrier_does_nothing_of_its_own(machine):
    machine.spec = spec()
    machine.accelerate()
    assert machine.gpu is None and machine.kernel.mounts == [] and machine.kernel.runs == []
    assert machine.state.verified == [] and machine.state.lines == [] and machine.stage == "prepare_mounts"


def test_a_healthy_gpu_is_verified_in_order_before_anything_is_exposed(machine):
    machine.accelerate()
    record = assets()["assets"]
    assert machine.state.verified == [("/dev/vda2", record)]
    # Read-only, no devices, no setuid; the partition is mounted directly, not through a loop file.
    read_only = precedent.MS_RDONLY | precedent.MS_NOSUID | precedent.MS_NODEV
    assert machine.kernel.mounts == [("/dev/vda2", "/.palimpsest/gpu", "squashfs", read_only)]
    runs = machine.kernel.runs
    assert runs[0] == gpu.smi("-h")  # The tool is proven runnable before a module is loaded.
    assert runs[1:3] == [
        ["/sbin/modprobe", "-d", "/.palimpsest/gpu", "nvidia"],
        ["/sbin/modprobe", "-d", "/.palimpsest/gpu", "nvidia_uvm"],
    ]
    assert runs[3] == gpu.smi("--query-gpu=index,uuid,driver_version", "--format=csv,noheader,nounits")
    assert runs[4] == gpu.smi("-pm", "1") and len(runs) == 5
    assert machine.state.nodes == gpu.device_nodes(195, 236, [0])
    assert machine.gpu == {"driver_version": DRIVER, "devices": [UUID_A]} and machine.stage == "gpu"
    events = [event for event, _ in machine.state.lines]
    assert events == ["gpu-assets", "gpu-request", "gpu-module", "gpu-module", "gpu"]
    assert machine.state.lines[-1][1] == {
        "ready": 1,
        "count": 1,
        "driver": DRIVER,
        "kernel": KERNEL,
        "persistence": 1,
    }
    # No line carries a device identity.
    assert UUID_A not in json.dumps(machine.state.lines)


def failing(machine, expected, *, mounted=True, loaded=()):
    assert code(machine.accelerate) == expected
    assert machine.gpu is None and machine.state.nodes is None and machine.stage == "gpu"
    assert bool(machine.kernel.mounts) is mounted
    modules = [argv[-1] for argv in machine.kernel.runs if argv[0] == "/sbin/modprobe"]
    assert tuple(modules) == tuple(loaded)
    assert "gpu" not in [event for event, _ in machine.state.lines]


def test_another_kernel_or_another_driver_than_the_carrier_ships_stops_before_any_effect(machine, monkeypatch):
    machine.spec["gpu"]["driver_version"] = "580.196.07"
    failing(machine, "gpu_driver_version_mismatch", mounted=False)
    assert machine.state.verified == [] and machine.kernel.runs == []
    machine.spec["gpu"]["driver_version"] = DRIVER
    monkeypatch.setattr(gpu.os, "uname", lambda: SimpleNamespace(release="6.8.0-147-generic"))
    failing(machine, "gpu_kernel_mismatch", mounted=False)
    assert machine.state.verified == [] and machine.kernel.runs == []


def test_a_driver_partition_that_is_absent_or_altered_is_never_mounted(machine, monkeypatch):
    monkeypatch.setattr(gpu, "verify_assets", lambda device, record: precedent.fail("gpu_assets_digest_mismatch"))
    failing(machine, "gpu_assets_digest_mismatch", mounted=False)
    monkeypatch.setattr(gpu, "assets_device", lambda device, number: precedent.fail("gpu_assets_missing"))
    failing(machine, "gpu_assets_missing", mounted=False)
    assert machine.kernel.runs == []
    os.unlink(machine.assets)
    failing(machine, "gpu_assets_manifest", mounted=False)


def test_a_tool_that_does_not_run_stops_the_boot_before_a_module_is_loaded(machine):
    machine.kernel.fail_on = ("-h",)
    failing(machine, "gpu_tool_unusable")


def test_a_module_that_does_not_load_is_a_missing_device_or_a_module_failure(machine):
    machine.kernel.fail_on = ("nvidia",)
    machine.state.pci = []
    failing(machine, "gpu_device_absent", loaded=("nvidia",))  # The flavor gave the instance no GPU.
    assert ("gpu-module", {"name": "nvidia", "loaded": 0, "pci": 0}) in machine.state.lines
    machine.kernel.runs.clear()
    machine.state.pci = ["0000:00:05.0"]
    failing(machine, "gpu_module_load_failed", loaded=("nvidia",))
    machine.kernel.runs.clear()
    machine.kernel.fail_on = ("nvidia_uvm",)
    failing(machine, "gpu_module_load_failed", loaded=("nvidia", "nvidia_uvm"))


def test_a_loaded_driver_of_another_version_or_count_is_refused(machine):
    machine.state.version = "535.288.01"
    failing(machine, "gpu_driver_version_mismatch", loaded=gpu.MODULES)
    machine.state.version = DRIVER
    for found, minors in ((["a", "b"], [0, 1]), (["a"], []), (["a", "b"], [0]), ([], [])):
        machine.kernel.runs.clear()
        machine.state.pci, machine.state.minors = found, minors
        failing(machine, "gpu_device_count_mismatch", loaded=gpu.MODULES)
    # Two requested, two present: accepted.
    machine.kernel.runs.clear()
    machine.state.pci, machine.state.minors = ["a", "b"], [0, 1]
    machine.spec["gpu"]["device_count"] = 2
    machine.kernel.smi = f"0, {UUID_A}, {DRIVER}\n1, {UUID_B}, {DRIVER}\n"
    machine.accelerate()
    assert machine.gpu["devices"] == [UUID_A, UUID_B] and set(machine.state.nodes) >= {"nvidia0", "nvidia1"}


def test_the_tools_answer_decides_and_persistence_is_only_a_convenience(machine):
    machine.kernel.fail_on = ("--query-gpu=index,uuid,driver_version",)
    assert code(machine.accelerate) == "gpu_smi_failed" and machine.gpu is None
    machine.kernel.fail_on = ()
    machine.kernel.smi = f"0, {UUID_A}, 535.288.01\n"
    assert code(machine.accelerate) == "gpu_driver_version_mismatch" and machine.gpu is None
    machine.kernel.smi = f"0, {UUID_A}, {DRIVER}\n"
    machine.kernel.fail_on = ("-pm",)
    machine.accelerate()
    assert machine.gpu is not None and machine.state.lines[-1][1]["persistence"] == 0


def test_the_gpu_step_runs_after_identification_and_exposure_after_composition(machine, monkeypatch):
    order = []
    monkeypatch.setattr(init.Runtime, "identify", lambda self: order.append("identify"))
    monkeypatch.setattr(init.Runtime, "compose", lambda self, mounts: order.append("compose") or (1, 2))
    monkeypatch.setattr(gpu.GpuRuntime, "accelerate", lambda self: order.append("accelerate"))
    monkeypatch.setattr(gpu.GpuRuntime, "expose", lambda self, root: order.append("expose " + root))
    machine.identify()
    assert machine.compose(["/lower"]) == (1, 2)  # No GPU was verified: nothing is exposed.
    machine.gpu = {"driver_version": DRIVER, "devices": [UUID_A]}
    assert machine.compose(["/lower"]) == (1, 2)
    assert order == ["identify", "accelerate", "compose", "compose", "expose /newroot"]


def test_the_driver_directory_is_bound_read_only_into_the_composed_root(machine, tmp_path):
    root = tmp_path / "newroot"
    (root / "etc/ld.so.conf.d").mkdir(parents=True)
    machine.expose(str(root))
    target = str(root / "usr/local/nvidia")
    bind, remount = machine.kernel.mounts
    assert bind == ("/.palimpsest/gpu/usr/local/nvidia", target, None, precedent.MS_BIND)
    assert remount[:2] == (None, target)
    wanted = precedent.MS_BIND | precedent.MS_REMOUNT | precedent.MS_RDONLY | precedent.MS_NOSUID | precedent.MS_NODEV
    assert remount[3] == wanted and not remount[3] & precedent.MS_NOEXEC  # nvidia-smi must run from it.
    assert machine.state.lines[-1] == (
        "gpu-root",
        {"target": "/usr/local/nvidia", "readonly": 1, "link": "made", "configuration": 1},
    )
    assert machine.stage == "expose_gpu"
    # An image that keeps files at the mount point is refused; nothing is mounted over them.
    machine.kernel.mounts.clear()
    occupied = tmp_path / "occupied"
    (occupied / "usr/local/nvidia/lib").mkdir(parents=True)
    assert code(machine.expose, str(occupied)) == "gpu_mountpoint_occupied" and machine.kernel.mounts == []


def test_a_full_volume_on_a_reboot_does_not_stop_a_verified_gpu_instance(machine, tmp_path, monkeypatch):
    root = tmp_path / "newroot"
    (root / "usr/local/nvidia").mkdir(parents=True)

    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(gpu, "link_tool", full)
    monkeypatch.setattr(gpu, "configure_libraries", full)
    machine.expose(str(root))
    assert len(machine.kernel.mounts) == 2
    assert machine.state.lines[-1][1] == {
        "target": "/usr/local/nvidia",
        "readonly": 1,
        "link": "failed",
        "configuration": 0,
    }


def test_a_link_where_the_conveniences_would_go_does_not_stop_the_instance(machine, tmp_path):
    """The image, or the user since the first boot, keeps a link at `/usr/local/bin` or `/etc/ld.so.conf.d`."""
    root, outside = tmp_path / "newroot", tmp_path / "outside"
    (root / "usr/local").mkdir(parents=True)
    (outside / "bin").mkdir(parents=True)
    (outside / "conf").mkdir()
    (root / "usr/local/bin").symlink_to(outside / "bin")
    (root / "etc").mkdir()
    (root / "etc/ld.so.conf.d").symlink_to(outside / "conf")
    machine.expose(str(root))
    assert len(machine.kernel.mounts) == 2 and machine.kernel.mounts[0][1] == str(root / "usr/local/nvidia")
    assert machine.state.lines[-1][1] == {
        "target": "/usr/local/nvidia",
        "readonly": 1,
        "link": "failed",
        "configuration": 0,
    }
    # Nothing was written through either link.
    assert os.listdir(outside / "bin") == [] and os.listdir(outside / "conf") == []
    # The mount point itself is different: a link there is refused, because nothing can be mounted safely.
    other = tmp_path / "other"
    (other / "usr").mkdir(parents=True)
    (other / "usr/local").symlink_to(outside)
    machine.kernel.mounts.clear()
    assert code(machine.expose, str(other)) == "gpu_unsafe_mountpoint" and machine.kernel.mounts == []


def test_the_supervisor_gets_the_driver_environment_only_for_a_gpu_instance(monkeypatch):
    lines = []
    monkeypatch.setattr(init, "console", lambda event, **fields: lines.append((event, fields)))

    class Supervisor:
        @classmethod
        def for_runtime(cls, runtime, *, console, log):
            assert log == init.WORKLOAD_LOG
            return SimpleNamespace(env={"PATH": "/usr/bin", "HOME": "/"})

    module = SimpleNamespace(Supervisor=Supervisor)
    refreshed = []
    plain = gpu.prepare(SimpleNamespace(gpu=None), module, refresh=lambda: refreshed.append(1) or "1")
    assert plain.env == {"PATH": "/usr/bin", "HOME": "/"} and refreshed == [] and lines == []
    # A runtime of the CPU sequence has no such attribute at all.
    assert gpu.prepare(SimpleNamespace(), module, refresh=lambda: "1").env == {"PATH": "/usr/bin", "HOME": "/"}
    value = gpu.prepare(SimpleNamespace(gpu={"devices": [UUID_A]}), module, refresh=lambda: refreshed.append(1) or "1")
    assert refreshed == [1] and lines == [("gpu-libraries", {"cache": "1", "path": "/usr/local/nvidia/lib"})]
    assert value.env == {
        "PATH": "/usr/bin:/usr/local/nvidia/bin",
        "HOME": "/",
        "LD_LIBRARY_PATH": "/usr/local/nvidia/lib",
    }


# --- staging --------------------------------------------------------------------------------------


def test_only_the_gpu_variant_stages_this_module_and_its_init_starts_there(tmp_path):
    tree, pins = make_tree(tmp_path)
    cpu = carrier.stage(tree, pins, tmp_path / "cpu")
    assert set(cpu) == set(carrier.GUEST_MODULES) and "hub_instance_gpu.py" not in cpu
    assert not (tmp_path / "cpu/bootstrap/hub_instance_gpu.py").exists()
    assert (tmp_path / "cpu/init").read_text() == carrier.INIT
    staged = carrier.stage(tree, pins, tmp_path / "gpu", modules=carrier.GPU_GUEST_MODULES, init=carrier.GPU_INIT)
    assert set(staged) == {*carrier.GUEST_MODULES, "hub_instance_gpu.py"}
    assert (tmp_path / "gpu/init").read_text() == carrier.GPU_INIT != carrier.INIT
    # The four shared modules are the same bytes in both variants.
    assert all(cpu[name] == staged[name] for name in carrier.GUEST_MODULES)
    with pytest.raises(carrier.CarrierError, match="unknown guest modules or init"):
        carrier.stage(tree, pins, tmp_path / "mixed", modules=carrier.GPU_GUEST_MODULES)
    with pytest.raises(carrier.CarrierError, match="unknown guest modules or init"):
        carrier.stage(tree, pins, tmp_path / "other", init="#!/bin/sh\nexec /bin/sh\n")


def test_the_staged_gpu_module_imports_its_siblings_the_way_init_runs_it(tmp_path):
    tree, pins = make_tree(tmp_path)
    carrier.stage(tree, pins, tmp_path / "work", modules=carrier.GPU_GUEST_MODULES, init=carrier.GPU_INIT)
    entry = tmp_path / "work/bootstrap/hub_instance_gpu.py"
    done = subprocess.run(
        [sys.executable, "-I", "-B", str(entry)], capture_output=True, text=True, timeout=60, cwd="/", check=False
    )
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.strip() == "palimpsest oci-root init refused: Linux root initramfs PID 1 required"
    # Past that refusal: flat import, install, and the CPU module's own start builds the GPU runtime.
    probe = (
        "import runpy\n"
        f"m = runpy.run_path({str(entry)!r}, run_name='staged')\n"
        "m['install'](); g = m['guest']\n"
        "g.console = lambda *a, **k: None\n"
        "runtime, ssh, supervisor = g.start()\n"
        "print(type(runtime).__name__, g.__name__, ssh.__name__, supervisor.__name__, 'gpu' in g.SPEC_OPTIONAL)\n"
    )
    done = subprocess.run(
        [sys.executable, "-I", "-B", "-c", probe], capture_output=True, text=True, timeout=60, cwd="/", check=False
    )
    assert done.stdout.split() == [
        "GpuRuntime",
        "hub_instance_root",
        "hub_instance_ssh",
        "hub_instance_supervisor",
        "True",
    ], done.stderr
