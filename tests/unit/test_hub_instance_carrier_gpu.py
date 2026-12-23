"""Offline checks of the GPU carrier variant's builder: its lock, the disk layout with a driver
partition, the module checks and the driver directory, on synthetic inputs. No package is unpacked,
no module is linked or loaded and no SquashFS image is made here; that happens only in the pinned
build container, and whether the result computes on a GPU is not shown by any of this.
"""

import hashlib
import json
import os
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_hub_instance_carrier_build import elf, refused

from palimpsest_local import hub_instance_carrier_build as build
from palimpsest_local import hub_instance_carrier_gpu as carrier_gpu
from palimpsest_local import hub_instance_gpu as guest_gpu

INPUTS = Path(__file__).resolve().parents[2] / "guest"
LOCK = INPUTS / "oci-root-carrier-gpu/inputs.lock.json"
REQUEST = LOCK.with_name("packages.json")
CPU_LOCK = INPUTS / "oci-root-carrier/inputs.lock.json"
DRIVER = "535.309.01"
RELEASE = "6.8.0-134-generic"


def gpu_lock():
    return deepcopy(json.loads(LOCK.read_text()))


def test_the_committed_gpu_lock_pins_one_kernel_and_the_driver_built_for_it_from_one_snapshot():
    lock = build.validate_lock(gpu_lock())
    request = json.loads(REQUEST.read_text())
    assert lock["schema"] == build.GPU_LOCK_SCHEMA and lock["kernel_release"] == request["kernel_release"]
    assert lock["driver_snapshot"] == request["driver"]["snapshot"] != lock["snapshot"] == request["snapshot"]
    assert lock["gpu"] == {
        "driver_version": request["driver"]["driver_version"],
        "module_directory": request["driver"]["module_directory"],
    }
    release, version = lock["kernel_release"], lock["gpu"]["driver_version"]
    assert (release, version) == (RELEASE, DRIVER)
    paired = "https://snapshot.ubuntu.com/ubuntu/" + lock["driver_snapshot"] + "/pool/"
    driver = {p["file"].split("_")[0]: p for p in lock["packages"] if p["role"] == "driver"}
    # The proprietary modules as Canonical built and signed them for exactly this kernel ABI, and the
    # user-space libraries and tool of the identical driver version. Nothing is compiled.
    assert set(driver) == {
        f"linux-objects-nvidia-535-{release}",
        f"linux-signatures-nvidia-{release}",
        "libnvidia-compute-535",
        "nvidia-utils-535",
    }
    assert all(p["url"].startswith(paired) and len(p["sha256"]) == 64 for p in driver.values())
    assert all("/pool/restricted/" in p["url"] for p in driver.values())
    for name in ("libnvidia-compute-535", "nvidia-utils-535"):
        assert driver[name]["file"].startswith(f"{name}_{version}-")
        assert driver[name]["size"] > 100_000  # The real package, not a transitional one of 13 kB.
    assert not any("open" in name or "server" in name for name in driver)  # Pascal needs the proprietary module.
    kernel = [p for p in lock["packages"] if p["file"].startswith(("linux-image-", "linux-modules-"))]
    assert sorted(p["file"].split("_")[0] for p in kernel) == [f"linux-image-{release}", f"linux-modules-{release}"]
    assert all(p["role"] == "runtime" and p["url"].startswith(paired) for p in kernel)
    # Everything else is the CPU carrier's snapshot.
    rest = [p for p in lock["packages"] if p not in kernel and p["role"] != "driver"]
    assert rest and all(p["url"].startswith("https://snapshot.ubuntu.com/ubuntu/" + lock["snapshot"]) for p in rest)
    assert {"binutils", "squashfs-tools", "kmod"} <= {
        p["file"].split("_")[0] for p in lock["packages"] if p["role"] == "builder"
    }


def test_the_cpu_carrier_lock_is_not_a_gpu_lock_and_names_no_driver():
    cpu = build.validate_lock(json.loads(CPU_LOCK.read_text()))
    assert cpu["schema"] == build.LOCK_SCHEMA and "gpu" not in cpu and "driver_snapshot" not in cpu
    assert not any(p["role"] == "driver" or "nvidia" in p["file"] for p in cpu["packages"])
    assert cpu["kernel_release"] != gpu_lock()["kernel_release"]
    # A CPU lock cannot carry the GPU variant's parts, and the reverse.
    with_driver = deepcopy(cpu)
    with_driver["packages"].append({**gpu_lock()["packages"][-1], "role": "driver"})
    assert "package record" in refused(build.validate_lock, with_driver)
    assert "fields" in refused(build.validate_lock, {**cpu, "gpu": gpu_lock()["gpu"]})
    assert "fields" in refused(build.validate_lock, {**gpu_lock(), "schema": build.LOCK_SCHEMA})


def _kernel(lock):
    return next(p for p in lock["packages"] if p["file"].startswith("linux-image-"))


def _driver(lock):
    return next(p for p in lock["packages"] if p["role"] == "driver")


def _other_snapshot(package, lock):
    package["url"] = package["url"].replace(lock["driver_snapshot"], lock["snapshot"])


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda lock: lock.pop("driver_snapshot"), "fields"),
        (lambda lock: lock.pop("gpu"), "fields"),
        (lambda lock: lock.update(driver_snapshot="latest"), "driver snapshot"),
        (lambda lock: lock.update(driver_snapshot=lock["snapshot"]), "driver snapshot"),
        (lambda lock: lock["gpu"].update(driver_version="535"), "gpu"),
        (lambda lock: lock["gpu"].update(driver_version="535.309.01-open"), "gpu"),
        (lambda lock: lock["gpu"].update(module_directory="../nvidia-535"), "gpu"),
        (lambda lock: lock["gpu"].update(module_directory="nvidia-580"), "gpu"),  # Another branch than the version.
        (lambda lock: lock["gpu"].update(extra=1), "gpu"),
        (lambda lock: lock.update(gpu=DRIVER), "gpu"),
        (lambda lock: _other_snapshot(_driver(lock), lock), "package record"),
        (lambda lock: _other_snapshot(_kernel(lock), lock), "one pinned pair"),
        (lambda lock: _kernel(lock).update(file=_kernel(lock)["file"].replace("134", "147")), "one pinned pair"),
        (lambda lock: lock.update(kernel_release="6.8.0-147-generic"), "one pinned pair"),
        (lambda lock: lock.update(packages=[p for p in lock["packages"] if p["role"] != "driver"]), "one pinned pair"),
        (
            lambda lock: lock.update(packages=[p for p in lock["packages"] if not p["file"].startswith("linux-")]),
            "one pinned pair",
        ),
    ],
)
def test_a_gpu_lock_is_refused_rather_than_partly_used(change, expected):
    lock = gpu_lock()
    change(lock)
    assert expected in refused(build.validate_lock, lock)


def test_the_driver_partition_lies_between_boot_and_a_last_state_partition():
    cpu = build.partition_script().decode()
    assert cpu == (
        "label: dos\nlabel-id: 0x50414c31\nunit: sectors\n"
        "start=2048, size=327680, type=83, bootable\n"
        "start=329728, size=131072, type=83\n"
    )  # The CPU carrier's table, byte for byte.
    assert build.partition_script(0) == cpu.encode()
    assets = 102 * 1024**2
    gpu = build.partition_script(assets).decode().splitlines()
    assert gpu[:4] == cpu.splitlines()[:4]
    assert gpu[4] == f"start=329728, size={assets // 512}, type=da"  # Non-FS data: nothing mounts it by type.
    # The state partition is still the last one, so that the guest can grow it.
    assert gpu[5] == f"start={329728 + assets // 512}, size=131072, type=83" and len(gpu) == 6
    assert carrier_gpu.PARTITION == 2
    for unaligned in (1, 512, 1024**2 + 512, -(1024**2)):
        assert "whole number of MiB" in refused(build.partition_script, unaligned)


def test_only_symbols_of_the_driver_modules_stop_the_build():
    report = (
        "depmod: WARNING: /w/lib/modules/6.8.0-134-generic/kernel/v4l2loopback/v4l2loopback.ko.zst"
        " needs unknown symbol video_ioctl2\n"
        "depmod: WARNING: /w/lib/modules/6.8.0-134-generic/kernel/nvidia-535/nvidia-uvm.ko"
        " needs unknown symbol nvUvmInterfaceRegisterGpu\n"
        "depmod: WARNING: /w/lib/modules/6.8.0-134-generic/kernel/nvidia-535/nvidia.ko needs unknown symbol acpi_video_x\n"
        "depmod: WARNING: could not open modules.builtin.modinfo\n"
    )
    modules = set(carrier_gpu.MODULE_FILES.values())
    assert carrier_gpu.unresolved_symbols(report, modules) == [
        "nvidia-uvm.ko: nvUvmInterfaceRegisterGpu",
        "nvidia.ko: acpi_video_x",
    ]
    assert carrier_gpu.unresolved_symbols(report.splitlines()[0] + "\n", modules) == []
    assert carrier_gpu.unresolved_symbols("", modules) == []


def test_the_symbol_check_asks_depmod_with_the_pinned_kernels_own_symbol_table(tmp_path):
    kernel = tmp_path / "packages"
    (kernel / "boot").mkdir(parents=True)
    calls = []

    def run(report=b"", code=0):
        def call(argv, **options):
            calls.append((argv, options))
            return SimpleNamespace(returncode=code, stderr=report)

        return call

    assert "System.map" in refused(carrier_gpu.check_symbols, tmp_path / "root", kernel, RELEASE, run())
    assert calls == []
    (kernel / "boot" / ("System.map-" + RELEASE)).write_text("ffffffff81000000 T _text\n")
    carrier_gpu.check_symbols(
        tmp_path / "root", kernel, RELEASE, run(b"depmod: WARNING: /x/other.ko needs unknown symbol y\n")
    )
    argv, options = calls[0]
    assert argv == [
        "depmod",
        "-n",
        "-e",
        "-F",
        str(kernel / "boot" / ("System.map-" + RELEASE)),
        "-b",
        str(tmp_path / "root"),
        RELEASE,
    ]
    assert options["env"] == build.archive.SAFE_ENV and options["check"] is False
    missing = b"depmod: WARNING: /x/kernel/nvidia-535/nvidia-uvm.ko needs unknown symbol nv_missing\n"
    message = refused(carrier_gpu.check_symbols, tmp_path / "root", kernel, RELEASE, run(missing))
    assert message == "driver modules import symbols the pinned kernel lacks: nvidia-uvm.ko: nv_missing"
    assert "failed" in refused(carrier_gpu.check_symbols, tmp_path / "root", kernel, RELEASE, run(code=1))


def test_the_modules_are_linked_by_the_packages_own_script_or_not_at_all(tmp_path):
    bits = tmp_path / "lib/modules" / RELEASE / "kernel/nvidia-535/bits"
    bits.mkdir(parents=True)
    ran = []

    def run(argv, **options):
        ran.append((argv, options["cwd"], options["env"]))
        return SimpleNamespace(returncode=0, stderr=b"")

    assert "lack the module objects" in refused(carrier_gpu.link_modules, tmp_path, RELEASE, "nvidia-535", run)
    (bits / "BUILD").write_text("#!/bin/sh\n")
    (bits / "SHA256SUMS").write_text("")
    (bits / "nvidia.ko.sig").write_bytes(b"sig")
    assert "lack the module signatures" in refused(carrier_gpu.link_modules, tmp_path, RELEASE, "nvidia-535", run)
    (bits / "nvidia-uvm.ko.sig").write_bytes(b"sig")
    assert "lack the module objects" in refused(carrier_gpu.link_modules, tmp_path, RELEASE, "nvidia-535srv", run)
    assert ran == []
    assert carrier_gpu.link_modules(tmp_path, RELEASE, "nvidia-535", run) == bits.parent
    assert ran == [(["sh", "./BUILD"], bits, build.archive.SAFE_ENV)]  # No network, no compiler, no other input.

    def failing(argv, **options):
        return SimpleNamespace(returncode=1, stderr=b"nvidia.ko: FAILED\n")

    assert "nvidia.ko: FAILED" in refused(carrier_gpu.link_modules, tmp_path, RELEASE, "nvidia-535", failing)


def test_a_module_must_be_this_driver_for_this_kernel_and_signed(tmp_path):
    module = tmp_path / "nvidia.ko"
    fields = {"version": DRIVER, "vermagic": RELEASE + " SMP preempt mod_unload modversions", "signer": "Canonical"}

    def run(argv):
        assert argv[:2] == ["modinfo", "-F"] and argv[3] == str(module)
        return (fields[argv[2]] + "\n").encode()

    module.write_bytes(b"\x7fELF" + b"module" * 50)
    assert "not signed" in refused(carrier_gpu.module_facts, module, RELEASE, DRIVER, run)
    module.write_bytes(b"\x7fELF" + b"module" * 50 + b"signature" + carrier_gpu.SIGNATURE_MARKER)
    facts = carrier_gpu.module_facts(module, RELEASE, DRIVER, run)
    assert facts["signer"] == "Canonical" and facts["sha256"] == hashlib.sha256(module.read_bytes()).hexdigest()
    for name, value, expected in (
        ("version", "535.288.01", "version differs from the lock"),
        ("vermagic", "6.8.0-147-generic SMP preempt mod_unload modversions", "built for another kernel"),
        ("vermagic", RELEASE + "x SMP", "built for another kernel"),
        ("signer", "", "signer is unreadable"),
    ):
        kept, fields[name] = fields[name], value
        assert expected in refused(carrier_gpu.module_facts, module, RELEASE, DRIVER, run)
        fields[name] = kept


def driver_tree(tmp_path, *, tool_needs=("libc.so.6", "libpthread.so.0", "libdl.so.2", "librt.so.1", "libm.so.6")):
    """The driver packages as `dpkg-deb -x` leaves them: versioned libraries, their links, the tool."""
    driver = tmp_path / "driver"
    libraries = driver / build.MULTIARCH
    libraries.mkdir(parents=True)
    (libraries / f"libcuda.so.{DRIVER}").write_bytes(elf(["libm.so.6", "libc.so.6", "libdl.so.2", "librt.so.1"]))
    (libraries / "libcuda.so.1").symlink_to(f"libcuda.so.{DRIVER}")
    (libraries / "libcuda.so").symlink_to("libcuda.so.1")
    (libraries / f"libnvidia-ml.so.{DRIVER}").write_bytes(elf(["libpthread.so.0", "libc.so.6", "ld-linux-x86-64.so.2"]))
    (libraries / "libnvidia-ml.so.1").symlink_to(f"libnvidia-ml.so.{DRIVER}")
    (libraries / f"libnvidia-ptxjitcompiler.so.{DRIVER}").write_bytes(elf(["libnvidia-ml.so.1", "libgcc_s.so.1"]))
    (libraries / "libnvidia-ptxjitcompiler.so.1").symlink_to(f"libnvidia-ptxjitcompiler.so.{DRIVER}")
    (driver / "usr/bin").mkdir(parents=True)
    (driver / "usr/bin/nvidia-smi").write_bytes(elf(list(tool_needs)))
    return driver


def test_the_driver_directory_holds_nvidias_libraries_only_and_needs_only_the_c_library_family(tmp_path):
    driver = driver_tree(tmp_path)
    record, needed = carrier_gpu.stage_userspace(driver, tmp_path / "staging", DRIVER)
    root = tmp_path / "staging/usr/local/nvidia"
    assert sorted(path.name for path in (root / "lib").iterdir()) == [
        "libcuda.so",
        "libcuda.so.1",
        f"libcuda.so.{DRIVER}",
        "libnvidia-ml.so.1",
        f"libnvidia-ml.so.{DRIVER}",
        "libnvidia-ptxjitcompiler.so.1",
        f"libnvidia-ptxjitcompiler.so.{DRIVER}",
    ]
    assert os.readlink(root / "lib/libcuda.so.1") == f"libcuda.so.{DRIVER}" and os.readlink(root / "lib64") == "lib"
    assert os.stat(root / "bin/nvidia-smi").st_mode & 0o777 == 0o755
    assert os.stat(root / "lib" / f"libcuda.so.{DRIVER}").st_mode & 0o777 == 0o644
    assert set(record["files"]) == {
        "bin/nvidia-smi",
        f"libcuda.so.{DRIVER}",
        f"libnvidia-ml.so.{DRIVER}",
        f"libnvidia-ptxjitcompiler.so.{DRIVER}",
    }
    assert record["links"]["libnvidia-ml.so.1"] == f"libnvidia-ml.so.{DRIVER}"
    # What the image must supply itself. None of it is copied next to the driver's libraries.
    assert needed == [
        "ld-linux-x86-64.so.2",
        "libc.so.6",
        "libdl.so.2",
        "libgcc_s.so.1",
        "libm.so.6",
        "libpthread.so.0",
        "librt.so.1",
    ]
    assert set(needed) <= carrier_gpu.IMAGE_LIBRARIES
    assert not any(path.name.startswith(("libc.", "libm.", "ld-")) for path in (root / "lib").iterdir())
    # What PID 1 needs in the carrier's own runtime to run the tool before the image is the root.
    assert carrier_gpu.tool_libraries(tmp_path / "staging") == (
        "libc.so.6",
        "libdl.so.2",
        "libm.so.6",
        "libpthread.so.0",
        "librt.so.1",
    )


@pytest.mark.parametrize(
    ("spoil", "expected"),
    [
        # A C library next to the driver's libraries would replace the image's on its library path.
        (lambda lib, driver: (lib / "libc.so.6").write_bytes(elf([])), "unexpected file in the driver library"),
        (lambda lib, driver: (lib / "libstdc++.so.6").write_bytes(elf([])), "unexpected file in the driver library"),
        (lambda lib, driver: (lib / "libOpenCL.so.1").symlink_to("libcuda.so.1"), "unexpected file in the driver"),
        (lambda lib, driver: (lib / "libnvidia-cfg.so.535.288.01").write_bytes(elf([])), "is not version 535.309.01"),
        (lambda lib, driver: (lib / "libnvidia-x.so.1").symlink_to("/etc/passwd"), "link leaves the directory"),
        (lambda lib, driver: (lib / "libnvidia-x.so.1").symlink_to("../libc.so.6"), "link leaves the directory"),
        (lambda lib, driver: (lib / "libnvidia-sub.so.1").mkdir(), "unexpected entry"),
        (
            lambda lib, driver: (lib / f"libnvidia-cfg.so.{DRIVER}").write_bytes(elf(["libX11.so.6"])),
            "outside the C library family: libX11.so.6",
        ),
        (lambda lib, driver: (lib / f"libnvidia-cfg.so.{DRIVER}").write_bytes(b"not an ELF file"), "not a 64-bit ELF"),
        (lambda lib, driver: (lib / "libnvidia-ml.so.1").unlink(), "lack libcuda.so.1 or libnvidia-ml.so.1"),
        (lambda lib, driver: (driver / "usr/bin/nvidia-smi").unlink(), "lack nvidia-smi"),
    ],
)
def test_a_driver_directory_that_could_shadow_or_miss_a_library_is_refused(tmp_path, spoil, expected):
    driver = driver_tree(tmp_path)
    spoil(driver / build.MULTIARCH, driver)
    assert expected in refused(carrier_gpu.stage_userspace, driver, tmp_path / "staging", DRIVER)


def test_a_tool_that_needs_more_than_the_c_library_is_refused(tmp_path):
    driver = driver_tree(tmp_path, tool_needs=("libc.so.6", "libncurses.so.6"))
    assert "outside the C library family: libncurses.so.6" in refused(
        carrier_gpu.stage_userspace, driver, tmp_path / "staging", DRIVER
    )


def test_the_driver_modules_are_staged_with_their_own_indexes_after_the_symbol_check(tmp_path):
    lock = {"kernel_release": RELEASE, "gpu": {"driver_version": DRIVER, "module_directory": "nvidia-535"}}
    kernel = tmp_path / "packages"
    source = kernel / "lib/modules" / RELEASE
    (source / "kernel/drivers/video").mkdir(parents=True)
    (source / "kernel/drivers/video/backlight.ko.zst").write_bytes(b"dependency")
    (source / "kernel/drivers/unrelated.ko.zst").write_bytes(b"unrelated")
    (source / "modules.builtin").write_text("kernel/drivers/i2c/i2c-core.ko\n")
    (source / "modules.builtin.modinfo").write_bytes(b"i2c_core.license=GPL\0")
    built = tmp_path / "built"
    built.mkdir()
    for name in carrier_gpu.MODULE_FILES.values():
        (built / name).write_bytes(name.encode() + carrier_gpu.SIGNATURE_MARKER)
    order = []

    def run(argv):
        if argv[0] == "depmod":
            order.append("depmod " + argv[2])
            target = Path(argv[2]) / "lib/modules" / RELEASE
            (target / "modules.dep").write_text(
                "kernel/nvidia-535/nvidia.ko: kernel/drivers/video/backlight.ko.zst\n"
                "kernel/nvidia-535/nvidia-uvm.ko: kernel/nvidia-535/nvidia.ko kernel/drivers/video/backlight.ko.zst\n"
                "kernel/drivers/video/backlight.ko.zst:\n"
                "kernel/drivers/unrelated.ko.zst:\n"
            )
            return b""
        assert argv[:2] == ["modinfo", "-F"]
        return {"version": DRIVER, "vermagic": RELEASE + " SMP", "signer": "Canonical Ltd."}[argv[2]].encode()

    def check(root, packages, release):
        order.append("check")
        assert (root / "lib/modules" / release / "kernel/nvidia-535/nvidia-uvm.ko").is_file() and packages == kernel

    staging = tmp_path / "staging"
    facts = carrier_gpu.stage_modules(built, kernel, staging, lock, tmp_path / "work", run, check)
    assert order == ["depmod " + str(tmp_path / "work/gpu-modules"), "check", "depmod " + str(staging)]
    target = staging / "lib/modules" / RELEASE
    assert sorted(str(path.relative_to(target)) for path in target.rglob("*.ko*")) == [
        "kernel/drivers/video/backlight.ko.zst",
        "kernel/nvidia-535/nvidia-uvm.ko",
        "kernel/nvidia-535/nvidia.ko",
    ]
    assert set(facts) == {
        "kernel/drivers/video/backlight.ko.zst",
        "kernel/nvidia-535/nvidia-uvm.ko",
        "kernel/nvidia-535/nvidia.ko",
    }
    assert facts["kernel/nvidia-535/nvidia.ko"]["signer"] == "Canonical Ltd."
    assert "signer" not in facts["kernel/drivers/video/backlight.ko.zst"]
    assert (target / "modules.order").read_text().splitlines() == sorted(facts)
    assert guest_gpu.MODULES == ("nvidia", "nvidia_uvm")  # What PID 1 asks modprobe for, from these indexes.

    def unresolved(root, packages, release):
        raise build.CarrierError("driver modules import symbols the pinned kernel lacks: nvidia.ko: x")

    message = refused(carrier_gpu.stage_modules, built, kernel, tmp_path / "s2", lock, tmp_path / "w2", run, unresolved)
    assert "import symbols" in message and not (tmp_path / "s2").exists()


def test_the_initramfs_gets_the_partition_record_and_the_tools_c_library_needs_only(tmp_path):
    packages, tree = tmp_path / "packages", tmp_path / "tree"
    libraries = packages / build.MULTIARCH
    libraries.mkdir(parents=True)
    for name in ("libc.so.6", "libpthread.so.0", "libdl.so.2"):
        (libraries / name).write_bytes(elf([] if name == "libc.so.6" else ["libc.so.6"]))
    (tree / build.MULTIARCH).mkdir(parents=True)
    (tree / build.MULTIARCH / "libc.so.6").write_bytes(elf([]))
    document = {
        "schema": guest_gpu.ASSETS_SCHEMA,
        "driver_version": DRIVER,
        "kernel_release": RELEASE,
        "partition": carrier_gpu.PARTITION,
        "assets": {"sha256": "a" * 64, "size": 106758144},
    }
    plan = carrier_gpu.Plan(tmp_path / "gpu.squashfs", {}, document, ("libdl.so.2", "libpthread.so.0"), packages)
    plan.extend(tree)
    written = tree / guest_gpu.ASSETS_FILE.lstrip("/")
    assert guest_gpu.validate_assets(json.loads(written.read_text())) == document
    assert os.stat(written).st_mode & 0o777 == 0o644
    assert sorted(path.name for path in (tree / build.MULTIARCH).iterdir()) == [
        "libc.so.6",
        "libdl.so.2",
        "libpthread.so.0",
    ]
    # No driver library, module or tool goes into the initramfs: they would be held in memory.
    assert not any("nvidia" in path.name or "cuda" in path.name for path in tree.rglob("*"))


def test_the_packer_arguments_fix_time_owner_and_order():
    ran = []
    staging = Path("/work/gpu")
    carrier_gpu.pack(staging, Path("/work/gpu.squashfs"), 1797724800, run=ran.append)
    argv = ran[0]
    assert argv[:3] == ["mksquashfs", "/work/gpu", "/work/gpu.squashfs"]
    for needle in ("-noappend", "-all-root", "-no-xattrs", "-no-exports"):
        assert needle in argv
    assert argv[argv.index("-processors") + 1] == "1"  # One thread: the block order is the input order.
    assert argv[argv.index("-mkfs-time") + 1] == argv[argv.index("-all-time") + 1] == "1797724800"
    assert argv[argv.index("-comp") + 1] == "zstd"


def test_the_receipt_of_a_gpu_disk_names_what_the_hub_must_be_told_and_a_cpu_receipt_does_not(tmp_path):
    (tmp_path / "disk.raw").write_bytes(b"disk bytes")
    digest = hashlib.sha256(b"disk bytes").hexdigest()
    clean = {"schema": build.SOURCE_SCHEMA, "commit": "a" * 40, "clean": True, "changed_paths": 0}
    cpu = {"disk": {"sha256": digest, "size": 10}, "lock_digest": "sha256:" + "1" * 64}
    assert set(build.write_receipts(tmp_path, cpu, clean, clean)) == {
        "schema",
        "commit",
        "clean",
        "changed_paths",
        "disk_sha256",
        "lock_digest",
    }
    gpu = {
        **cpu,
        "contract": "palimpsest.instance.oci-root.carrier.v1",
        "kernel_release": RELEASE,
        "gpu": {"driver_version": DRIVER, "partition": 2, "assets": {"sha256": "b" * 64, "size": 4096}},
    }
    source = build.write_receipts(tmp_path, gpu, clean, clean)
    assert (source["variant"], source["kernel_release"], source["disk_bytes"]) == ("gpu", RELEASE, 10)
    assert source["gpu"] == gpu["gpu"]
    # The two keys a Hub carrier record adds for a GPU carrier, as strings; the Glance id and hash are the operator's.
    assert source["hub_carrier"] == {
        "contract": "palimpsest.instance.oci-root.carrier.v1",
        "gpu_driver_version": DRIVER,
        "disk_bytes": "10",
    }
    assert json.loads((tmp_path / "source.json").read_text()) == source
