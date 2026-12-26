"""Offline checks of the oci-root carrier's initramfs staging. The inputs are small stand-in files:
no kernel, interpreter or SSH server is involved, no disk is built and nothing boots.
"""

import gzip
import hashlib
import os
import re
import stat
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

from palimpsest_local import hub_instance_carrier as carrier
from palimpsest_local import hub_instance_root, hub_instance_ssh

KERNEL = "6.8.0-147-generic"
SOURCES = Path(carrier.__file__).resolve().parent


def make_tree(tmp_path):
    tree = tmp_path / "tree"
    files = {name: 0o755 for name in carrier.REQUIRED_FILES if name != "bin/sh"}
    files[hub_instance_root.CA_BUNDLE.lstrip("/")] = 0o644
    for index in carrier.MODULE_INDEXES:
        files[f"lib/modules/{KERNEL}/{index}"] = 0o644
    pins = {"schema": carrier.PINS_SCHEMA, "kernel_release": KERNEL, "files": {}, "symlinks": {"bin/sh": "busybox"}}
    for name, mode in files.items():
        path = tree / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = ("stand-in for " + name).encode()
        path.write_bytes(data)
        os.chmod(path, mode)
        pins["files"][name] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "mode": mode}
    (tree / "bin/sh").symlink_to("busybox")
    return tree, pins


def refused(call, *args):
    with pytest.raises(carrier.CarrierError) as error:
        call(*args)
    return str(error.value)


def test_every_helper_the_guest_executes_by_path_is_a_required_carrier_file():
    used = set()
    # nova_ceph_boot is included for the helpers hub_instance_root reuses (`_unique_label`: blkid).
    for name in ("hub_instance_root.py", "hub_instance_supervisor.py", "nova_ceph_boot.py"):
        used |= set(re.findall(r'\["(/s?bin/[a-z0-9.]+)"', (SOURCES / name).read_text()))
    used -= {"/sbin/ip", "/sbin/modinfo", "/bin/mount", "/bin/umount"}  # Only the Ceph precedent's own paths.
    assert {"/sbin/modprobe", "/sbin/sfdisk", "/sbin/e2fsck", "/sbin/resize2fs", "/sbin/losetup", "/sbin/blkid"} <= used
    assert carrier.INIT.startswith("#!/bin/sh\n") and "bin/sh" in carrier.REQUIRED_FILES
    assert {path.lstrip("/") for path in used} <= set(carrier.REQUIRED_FILES)
    view = hub_instance_root.CARRIER_VIEW + "/"
    for path in (hub_instance_ssh.SERVER, hub_instance_ssh.KEYGEN, hub_instance_ssh.BUSYBOX):
        assert path.startswith(view) and path.removeprefix(view) in carrier.REQUIRED_FILES


def test_initramfs_is_deterministic_and_holds_only_pinned_inputs_and_the_guest_modules(tmp_path):
    tree, pins = make_tree(tmp_path)
    first = carrier.build_initramfs(tree, pins, tmp_path / "work1", tmp_path / "a.img")
    second = carrier.build_initramfs(tree, pins, tmp_path / "work2", tmp_path / "b.img")
    assert first == second and (tmp_path / "a.img").read_bytes() == (tmp_path / "b.img").read_bytes()
    assert first["contract"] == hub_instance_root.CARRIER_CONTRACT and first["kernel_release"] == KERNEL
    assert set(first["guest_modules"]) == set(carrier.GUEST_MODULES)
    for name, record in first["guest_modules"].items():
        assert record["sha256"] == hashlib.sha256((SOURCES / name).read_bytes()).hexdigest()
    staged = {path.relative_to(tmp_path / "work1").as_posix() for path in (tmp_path / "work1").rglob("*")}
    staged_files = {name for name in staged if not (tmp_path / "work1" / name).is_dir()}
    assert staged_files == set(pins["files"]) | {"bin/sh", "init"} | {"bootstrap/" + m for m in carrier.GUEST_MODULES}
    archive = gzip.decompress((tmp_path / "a.img").read_bytes())
    assert b"dev/console\0" in archive and b"bootstrap/hub_instance_root.py\0" in archive
    assert (tmp_path / "work1/init").read_text() == carrier.INIT and os.access(tmp_path / "work1/init", os.X_OK)
    with pytest.raises(FileExistsError):
        carrier.build_initramfs(tree, pins, tmp_path / "work1", tmp_path / "c.img")


def test_the_archive_does_not_depend_on_the_builders_umask(tmp_path):
    """Review P2-3: directory modes came from the umask (0755 under 022, 0700 under 077)."""
    tree, pins = make_tree(tmp_path)
    images = []
    for mask in (0o022, 0o077, 0o002):
        previous = os.umask(mask)
        try:
            carrier.build_initramfs(tree, pins, tmp_path / f"work{mask}", tmp_path / f"{mask}.img")
        finally:
            os.umask(previous)
        images.append((tmp_path / f"{mask}.img").read_bytes())
        modes = {stat.S_IMODE(p.stat().st_mode) for p in (tmp_path / f"work{mask}").rglob("*") if p.is_dir()}
        assert modes == {0o755}
    assert images[0] == images[1] == images[2]


def test_staged_guest_modules_import_each_other_the_way_init_runs_them(tmp_path):
    """`/init` runs `python3 -I`, which leaves the script directory off sys.path."""
    tree, pins = make_tree(tmp_path)
    carrier.stage(tree, pins, tmp_path / "work")
    entry = tmp_path / "work/bootstrap/hub_instance_root.py"
    done = subprocess.run(
        [sys.executable, "-I", "-B", str(entry)], capture_output=True, text=True, timeout=60, cwd="/", check=False
    )
    # Every sibling was imported; then the program refused because this is not PID 1 of a VM.
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr.strip() == "palimpsest oci-root init refused: Linux root initramfs PID 1 required"


def test_a_tree_that_differs_from_its_pins_is_refused(tmp_path):
    tree, pins = make_tree(tmp_path)
    (tree / "etc/extra.conf").write_text("unpinned")
    assert refused(carrier.stage, tree, pins, tmp_path / "w1") == "carrier input not pinned: etc/extra.conf"
    (tree / "etc/extra.conf").unlink()
    (tree / "bin/busybox").write_bytes(b"changed")
    assert refused(carrier.stage, tree, pins, tmp_path / "w2") == "carrier input not pinned: bin/busybox"
    tree, pins = make_tree(tmp_path / "again")
    os.chmod(tree / "sbin/sfdisk", 0o700)
    assert refused(carrier.stage, tree, pins, tmp_path / "w3") == "carrier input not pinned: sbin/sfdisk"
    os.chmod(tree / "sbin/sfdisk", 0o755)
    (tree / "bin/sh").unlink()
    (tree / "bin/sh").symlink_to("/etc/passwd")
    assert refused(carrier.stage, tree, pins, tmp_path / "w4") == "carrier input not pinned: bin/sh"
    (tree / "bin/sh").unlink()
    assert refused(carrier.stage, tree, pins, tmp_path / "w5") == "carrier input missing a pinned path"
    os.mkfifo(tree / "bin/sh")
    assert refused(carrier.stage, tree, pins, tmp_path / "w6") == "carrier input is a special file: bin/sh"
    assert not any((tmp_path / name).exists() for name in ("w1", "w2", "w3", "w4", "w5", "w6"))


def test_credentials_cannot_be_pinned_into_the_generic_carrier(tmp_path):
    tree, pins = make_tree(tmp_path)
    key = b"-----BEGIN OPENSSH " + b"PRIVATE KEY-----\nstand-in, not a key\n"
    (tree / "etc/host").write_bytes(key)
    os.chmod(tree / "etc/host", 0o600)
    pins["files"]["etc/host"] = {"sha256": hashlib.sha256(key).hexdigest(), "size": len(key), "mode": 0o600}
    assert "private key material: etc/host" in refused(carrier.stage, tree, pins, tmp_path / "work")
    for name in ("bootstrap-seed/seed.json", "root/.ssh/id_ed25519", "etc/openstack/clouds.yaml"):
        changed = deepcopy(pins)
        changed["files"][name] = {"sha256": "0" * 64, "size": 1, "mode": 0o600}
        assert refused(carrier.validate_pins, changed) == "carrier pins: credential-like path " + name


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (lambda p: p.update(schema="other"), "schema"),
        (lambda p: p.update(extra=1), "fields"),
        (lambda p: p.update(kernel_release="../x"), "kernel release"),
        (lambda p: p["files"].pop("sbin/resize2fs"), "required file missing sbin/resize2fs"),
        (lambda p: p["files"].pop("pal/bin/dropbear"), "required file missing pal/bin/dropbear"),
        (lambda p: p["files"].pop("sbin/blkid"), "required file missing sbin/blkid"),
        (lambda p: p["symlinks"].pop("bin/sh"), "required file missing bin/sh"),
        (lambda p: p["symlinks"].update({"bin/sh": "missing"}), "required file does not resolve bin/sh"),
        (lambda p: p["symlinks"].update({"bin/sh": "../../outside"}), "required file does not resolve bin/sh"),
        (lambda p: p["symlinks"].update({"bin/sh": "/bin/busybox", "bin/x": "sh"}), None),
        (lambda p: p["symlinks"].update({"bin/sh": "loop", "bin/loop": "sh"}), "required file does not resolve bin/sh"),
        (lambda p: p["files"]["sbin/blkid"].update(mode=0o644), "required file is not executable sbin/blkid"),
        (lambda p: p["files"]["bin/busybox"].update(mode=0o644), "required file is not executable bin/sh"),
        (lambda p: p["files"].pop(f"lib/modules/{KERNEL}/modules.dep"), "module index missing modules.dep"),
        (lambda p: p["files"].update({"init": p["files"]["bin/busybox"]}), "builder-owned path init"),
        (
            lambda p: p["files"].update({"bootstrap/x.py": p["files"]["bin/busybox"]}),
            "builder-owned path bootstrap/x.py",
        ),
        (lambda p: p["files"].update({".palimpsest/x": p["files"]["bin/busybox"]}), "builder-owned path .palimpsest/x"),
        (lambda p: p["files"].update({"../x": p["files"]["bin/busybox"]}), "invalid bounded archive path"),
        (lambda p: p["files"]["bin/busybox"].update(mode=0o4755), "file record bin/busybox"),
        (lambda p: p["files"]["bin/busybox"].update(mode=0o777), "file record bin/busybox"),
        (lambda p: p["files"]["bin/busybox"].update(sha256="ABC"), "file record bin/busybox"),
        (lambda p: p["files"]["bin/busybox"].update(size=True), "file record bin/busybox"),
        (lambda p: p["symlinks"].update({"bin/busybox": "x"}), "path pinned twice"),
        (lambda p: p["symlinks"].update({"bin/x": ""}), "symlink bin/x"),
    ],
)
def test_pin_manifest_is_refused_rather_than_partly_used(tmp_path, change, expected):
    _, pins = make_tree(tmp_path)
    change(pins)
    if expected is None:
        assert carrier.validate_pins(pins) is pins
    else:
        assert refused(carrier.validate_pins, pins).endswith(expected)
