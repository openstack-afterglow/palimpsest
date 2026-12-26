"""Offline checks of the oci-root carrier's Linux builder: the lock, the ELF and module closures and
the disk arithmetic, on synthetic inputs. No package is unpacked, no filesystem or disk is made and
nothing boots here; the build itself runs only in the pinned container.
"""

import hashlib
import json
import os
import struct
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import pytest

from palimpsest_local import hub_instance_carrier as carrier
from palimpsest_local import hub_instance_carrier_build as build
from palimpsest_local import hub_instance_root

LOCK = Path(__file__).resolve().parents[2] / "guest/oci-root-carrier/inputs.lock.json"
REQUEST = LOCK.with_name("packages.json")


def refused(call, *args):
    with pytest.raises(build.CarrierError) as error:
        call(*args)
    return str(error.value)


def elf(needed=(), *, dynamic=True):
    """A minimal 64-bit little-endian ELF with one PT_LOAD and, optionally, a PT_DYNAMIC."""
    strings = b"\0" + b"".join(name.encode() + b"\0" for name in needed)
    offsets, position = [], 1
    for name in needed:
        offsets.append(position)
        position += len(name) + 1
    headers = 64 + 2 * 56
    table_offset = headers
    dynamic_offset = table_offset + len(strings)
    address = 0x400000
    entries = b"".join(struct.pack("<qQ", 1, offset) for offset in offsets)
    entries += struct.pack("<qQ", 5, address + table_offset) + struct.pack("<qQ", 0, 0)
    body = strings + entries
    header = (
        b"\x7fELF\x02\x01\x01" + b"\0" * 9 + struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
    )
    load = struct.pack("<IIQQQQQQ", 1, 5, 0, address, address, headers + len(body), headers + len(body), 4096)
    kind = 2 if dynamic else 4
    dyn = struct.pack("<IIQQQQQQ", kind, 6, dynamic_offset, 0, 0, len(entries), len(entries), 8)
    return header + load + dyn + body


def test_the_committed_lock_is_valid_and_pins_every_requested_package_by_sha256():
    lock = build.validate_lock(json.loads(LOCK.read_text()))
    request = json.loads(REQUEST.read_text())
    assert lock["snapshot"] == request["snapshot"] and lock["kernel_release"] == request["kernel_release"]
    assert lock["builder_image"]["reference"] == request["builder_image"]
    for role in build.ROLES:
        pinned = {package["file"].split("_")[0] for package in lock["packages"] if package["role"] == role}
        assert set(request[role]) <= pinned, role
    release = lock["kernel_release"]
    assert any(p["file"].startswith(f"linux-image-{release}_") for p in lock["packages"])
    assert all(
        p["url"].startswith("https://snapshot.ubuntu.com/ubuntu/" + lock["snapshot"] + "/pool/")
        for p in lock["packages"]
    )
    assert build.lock_digest(lock) == build.lock_digest(json.loads(LOCK.read_text()))
    # Every executable the guest needs has a source in the pinned packages' layout.
    assert {name for name in carrier.REQUIRED_FILES if name != hub_instance_root.CA_BUNDLE.lstrip("/")} <= set(
        build.EXECUTABLES
    ) | set(build.SYMLINKS)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda lock: lock.update(extra=1), "fields"),
        (lambda lock: lock.update(schema="x"), "fields"),
        (lambda lock: lock["builder_image"].update(digest="sha256:abc"), "builder image"),
        (lambda lock: lock["builder_image"].update(platform="linux/arm64"), "builder image"),
        (lambda lock: lock["builder_image"].update(reference="ubuntu"), "builder image"),
        (lambda lock: lock.update(snapshot="latest"), "snapshot"),
        (lambda lock: lock.update(source_date_epoch=0), "source date"),
        (lambda lock: lock.update(kernel_release="../x"), "kernel release"),
        (lambda lock: lock.update(packages=[]), "packages"),
        (lambda lock: lock["packages"][0].update(sha256="0" * 63), "package record"),
        (lambda lock: lock["packages"][0].update(size=0), "package record"),
        (lambda lock: lock["packages"][0].update(file="../evil_1_amd64.deb"), "package record"),
        (lambda lock: lock["packages"][0].update(url="http://example.test/x.deb"), "package record"),
        (lambda lock: lock["packages"][0].update(url=lock["packages"][0]["url"] + " x"), "package record"),
        (lambda lock: lock["packages"][0].update(role="other"), "package record"),
        (lambda lock: lock["packages"].append(dict(lock["packages"][0])), "package listed twice"),
    ],
)
def test_a_lock_is_refused_rather_than_partly_used(change, expected):
    lock = deepcopy(json.loads(LOCK.read_text()))
    change(lock)
    assert expected in refused(build.validate_lock, lock)


def test_an_archive_that_differs_from_the_lock_is_never_unpacked(tmp_path):
    data = b"not the pinned archive"
    package = {
        "role": "runtime",
        "file": "x_1_amd64.deb",
        "sha256": hashlib.sha256(data).hexdigest(),
        "size": len(data),
    }
    (tmp_path / "x_1_amd64.deb").write_bytes(data)
    ran = []
    lock = {"packages": [package, {**package, "role": "builder", "file": "b_1_amd64.deb"}]}
    build.unpack(lock, "runtime", tmp_path, tmp_path / "out", run=lambda argv: ran.append(argv))
    assert ran == [["dpkg-deb", "-x", str(tmp_path / "x_1_amd64.deb"), str(tmp_path / "out")]]
    (tmp_path / "x_1_amd64.deb").write_bytes(b"not the pinned archivE")
    ran.clear()
    assert "differs from the lock: x_1_amd64.deb" in refused(build.unpack, lock, "runtime", tmp_path, tmp_path / "out")
    assert ran == []


def test_elf_dependencies_are_read_from_the_file_itself(tmp_path):
    (tmp_path / "tool").write_bytes(elf(["libc.so.6", "libz.so.1"]))
    (tmp_path / "static").write_bytes(elf([], dynamic=False))
    (tmp_path / "script").write_bytes(b"#!/bin/sh\n" + b"x" * 100)
    assert build.elf_needed(tmp_path / "tool") == ["libc.so.6", "libz.so.1"]
    assert build.elf_needed(tmp_path / "static") == []
    assert build.elf_needed(tmp_path / "script") is None


def test_ssh_elf_relocation_applies_to_both_direct_exec_and_fexecve(tmp_path):
    ran = []
    build.relocate_ssh_tools(tmp_path, ran.append)
    prefix = "/.palimpsest/carrier/usr/lib/x86_64-linux-gnu"
    assert ran == [
        [
            "patchelf",
            "--set-interpreter",
            prefix + "/ld-linux-x86-64.so.2",
            "--force-rpath",
            "--set-rpath",
            prefix,
            "--no-default-lib",
            str(tmp_path / "pal/bin" / binary),
        ]
        for binary in ("dropbear", "dropbearkey")
    ]


def test_the_library_closure_comes_only_from_the_pinned_packages_and_a_missing_library_fails(tmp_path):
    packages, tree = tmp_path / "packages", tmp_path / "tree"
    libraries = packages / build.MULTIARCH
    libraries.mkdir(parents=True)
    (libraries / "libc.so.6").write_bytes(elf(["ld-linux-x86-64.so.2"]))
    (libraries / "ld-linux-x86-64.so.2").write_bytes(elf([], dynamic=False))
    (libraries / "libreal.so.1.2").write_bytes(elf(["libc.so.6"]))
    (libraries / "liba.so.1").symlink_to("libreal.so.1.2")
    (libraries / "unused.so").write_bytes(elf([]))
    (tree / "bin").mkdir(parents=True)
    (tree / "bin/tool").write_bytes(elf(["liba.so.1"]))
    build.copy_file(libraries / "ld-linux-x86-64.so.2", tree / build.LOADER, 0o755)
    assert build.add_libraries(packages, tree) == ["ld-linux-x86-64.so.2", "liba.so.1", "libc.so.6"]
    copied = tree / build.MULTIARCH
    assert sorted(path.name for path in copied.iterdir()) == ["ld-linux-x86-64.so.2", "liba.so.1", "libc.so.6"]
    assert not (copied / "liba.so.1").is_symlink() and (copied / "liba.so.1").read_bytes() == elf(["libc.so.6"])
    assert os.stat(tree / build.LOADER).st_mode & 0o777 == 0o755  # Still executable: the kernel runs it.
    (tree / "bin/other").write_bytes(elf(["libmissing.so.9", "libgone.so.1"]))
    assert refused(build.add_libraries, packages, tree) == "no pinned package provides: libgone.so.1 libmissing.so.9"
    # A link that leaves the unpacked packages is not followed.
    (libraries / "libout.so.1").symlink_to("/etc/passwd")
    assert "lack" in refused(build.find_library, packages, "libout.so.1")
    assert "unexpected library name" in refused(build.find_library, packages, "../x")


def test_only_the_wanted_loadable_modules_and_their_dependencies_are_selected():
    dependencies = (
        "kernel/fs/overlayfs/overlay.ko.zst:\n"
        "kernel/drivers/net/virtio_net.ko.zst: kernel/drivers/net/net_failover.ko.zst kernel/net/core/failover.ko.zst\n"
        "kernel/drivers/net/net_failover.ko.zst: kernel/net/core/failover.ko.zst\n"
        "kernel/net/core/failover.ko.zst:\n"
        "kernel/sound/unrelated.ko.zst:\n"
    )
    builtin = "kernel/drivers/block/virtio_blk.ko\nkernel/fs/squashfs/squashfs.ko\n"
    selected = build.module_closure(dependencies, builtin, ("virtio_blk", "overlay", "virtio_net", "squashfs"))
    assert selected == [
        "kernel/drivers/net/net_failover.ko.zst",
        "kernel/drivers/net/virtio_net.ko.zst",
        "kernel/fs/overlayfs/overlay.ko.zst",
        "kernel/net/core/failover.ko.zst",
    ]
    assert build.module_name("kernel/x/virtio-net.ko.zst") == "virtio_net"
    assert refused(build.module_closure, dependencies, builtin, ("ext4",)) == "the pinned kernel has no module ext4"


def grub_images(core_sectors=60):
    boot = bytearray(512)
    struct.pack_into("<Q", boot, 0x5C, 1)
    boot[510:] = b"\x55\xaa"
    boot[0:3] = b"\xeb\x63\x90"
    core = bytearray(os.urandom(core_sectors * 512 - 100))
    struct.pack_into("<QHH", core, 512 - 12, 2, core_sectors - 1, 0x820)
    return bytes(boot), bytes(core)


def test_grub_is_embedded_around_the_partition_table_and_before_the_first_partition(tmp_path):
    disk = tmp_path / "disk.raw"
    table = bytearray(512)
    table[440:444] = b"PAL1"
    table[446:462] = b"\x80" + b"P" * 15
    table[510:] = b"\x55\xaa"
    disk.write_bytes(bytes(table) + b"\0" * (build.FIRST_SECTOR * 512))
    boot, core = grub_images()
    build.embed_grub(disk, boot, core)
    written = disk.read_bytes()
    assert written[:440] == boot[:440] and written[440:512] == bytes(table[440:])  # The table is kept.
    assert written[512 : 512 + len(core)] == core
    assert written[512 + len(core) : build.FIRST_SECTOR * 512] == b"\0" * (build.FIRST_SECTOR * 512 - 512 - len(core))
    # Defaults that the placement relies on are checked, not assumed.
    moved = bytearray(boot)
    struct.pack_into("<Q", moved, 0x5C, 34)
    assert "sector 1" in refused(build.embed_grub, disk, bytes(moved), core)
    wrong = bytearray(core)
    struct.pack_into("<QHH", wrong, 512 - 12, 2, 7, 0x820)
    assert "block list" in refused(build.embed_grub, disk, boot, bytes(wrong))
    big_boot, big_core = grub_images(core_sectors=build.FIRST_SECTOR)
    assert "does not fit" in refused(build.embed_grub, disk, big_boot, big_core)
    blank = tmp_path / "blank.raw"
    blank.write_bytes(b"\0" * 4096)
    assert "no partition table" in refused(build.embed_grub, blank, boot, core)


def test_the_disk_layout_has_a_boot_and_a_last_state_partition_and_grub_boots_by_label():
    script = build.partition_script().decode()
    assert (
        "label: dos" in script
        and f"start={build.FIRST_SECTOR}, size={build.BOOT_BYTES // 512}, type=83, bootable" in script
    )
    # The state partition is the last one, so the guest can grow it to the end of the volume.
    assert script.rstrip().splitlines()[-1] == (
        f"start={build.FIRST_SECTOR + build.BOOT_BYTES // 512}, size={build.STATE_BYTES // 512}, type=83"
    )
    configuration = build.grub_configuration()
    assert f"search.fs_label {build.BOOT_LABEL} root" in configuration and "console=ttyS0,115200n8" in configuration
    assert configuration.rstrip().endswith("initrd /initrd.img\nboot")
    assert "seed" not in configuration and "token" not in configuration


def test_the_ca_bundle_is_the_packages_certificates_in_name_order(tmp_path):
    directory = tmp_path / "usr/share/ca-certificates/mozilla"
    directory.mkdir(parents=True)
    for index in range(60):
        (directory / f"ca{index:02d}.crt").write_text(
            f"-----BEGIN CERTIFICATE-----\n{index}\n-----END CERTIFICATE-----\n"
        )
    bundle = build.ca_bundle(tmp_path).decode()
    assert bundle.count("BEGIN CERTIFICATE") == 60 and bundle.index("\n0\n") < bundle.index("\n59\n")
    (directory / "ca00.crt").unlink()
    for index in range(1, 12):
        (directory / f"ca{index:02d}.crt").unlink()
    assert "incomplete" in refused(build.ca_bundle, tmp_path)


def test_the_build_refuses_to_run_outside_a_root_linux_container(capsys, tmp_path):
    if os.sys.platform == "linux" and os.geteuid() == 0:
        pytest.skip("this is a root Linux process")
    assert (
        build.main(
            ["--lock", str(LOCK), "--archives", str(tmp_path), "--work", str(tmp_path), "--output", str(tmp_path)]
        )
        == 2
    )
    assert "root Linux build container is required" in capsys.readouterr().err


def test_the_builder_records_the_commit_whether_the_tree_was_clean_and_the_expected_disk_digest(tmp_path):
    """Review P3: a disk must say what it was built from and what it must hash to."""

    def git(status, commit="a" * 40, code=0):
        def run(argv, capture_output, text, check):
            assert argv[:3] == ["git", "-C", str(tmp_path)]
            out = commit + "\n" if argv[3] == "rev-parse" else status
            return SimpleNamespace(returncode=code, stdout=out)

        return run

    clean = build.source_state(tmp_path, run=git(""))
    assert clean == {"schema": build.SOURCE_SCHEMA, "commit": "a" * 40, "clean": True, "changed_paths": 0}
    dirty = build.source_state(tmp_path, run=git(" M src/x.py\n?? new.py\n"))
    assert dirty["clean"] is False and dirty["changed_paths"] == 2 and dirty["commit"] == "a" * 40
    # Git cannot be asked, or there is no commit: never called clean.
    assert build.source_state(tmp_path, run=git("", code=128)) == {
        "schema": build.SOURCE_SCHEMA,
        "commit": None,
        "clean": False,
        "changed_paths": None,
    }

    def absent(*args, **kwargs):
        raise FileNotFoundError("git")

    assert build.source_state(tmp_path, run=absent)["clean"] is False
    (tmp_path / "disk.raw").write_bytes(b"disk bytes")
    digest = hashlib.sha256(b"disk bytes").hexdigest()
    document = {"disk": {"sha256": digest, "size": 10}, "lock_digest": "sha256:" + "1" * 64}
    source = build.write_receipts(tmp_path, document, clean, clean)
    assert source["clean"] is True and source["disk_sha256"] == digest
    assert (tmp_path / "disk.raw.sha256").read_text() == digest + "  disk.raw\n"  # `sha256sum -c` format.
    assert json.loads((tmp_path / "source.json").read_text()) == source
    # Changed during the build, or another commit afterwards: not clean.
    assert build.write_receipts(tmp_path, document, clean, dirty)["clean"] is False
    moved = {**clean, "commit": "b" * 40}
    assert build.write_receipts(tmp_path, document, clean, moved)["clean"] is False
    # A disk that is not the one the build reported gets no receipt.
    (tmp_path / "disk.raw").write_bytes(b"other bytes")
    (tmp_path / "disk.raw.sha256").unlink()
    refused(build.write_receipts, tmp_path, document, clean, clean)
    assert not (tmp_path / "disk.raw.sha256").exists()
