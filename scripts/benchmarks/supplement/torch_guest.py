"""Fixed B1 guest actions. No credentials or SSH transport in the workload."""

import base64
import hashlib
import json
import os
import subprocess
import time
import traceback
import zlib
from pathlib import Path

cfg = json.loads(Path("/opt/b1-input.json").read_text())
result = {"nonce": cfg["nonce"], "arm": cfg["arm"]}


def cmd(*args, timeout=600):
    return subprocess.check_output(args, text=True, timeout=timeout, stderr=subprocess.STDOUT).strip()


def disk(key):
    vid = cfg[key]
    for _ in range(120):
        devices = json.loads(cmd("lsblk", "-Jb", "-o", "NAME,TYPE,SIZE,SERIAL,MOUNTPOINTS,FSTYPE"))["blockdevices"]
        matches = [
            d for d in devices if d["serial"] in (vid, vid[:20], vid.replace("-", "")[:20], vid.replace("-", ""))
        ]
        if matches:
            (row,) = matches
            gib = 12 if key == "store" else cfg["gold_gib"]
            if row["type"] != "disk" or int(row["size"]) != gib * 2**30:
                raise RuntimeError("unexpected device")
            if any(any(x["mountpoints"]) for x in [row, *row.get("children", [])]):
                raise RuntimeError(f"{key} already mounted")
            return row
        time.sleep(2)
    raise TimeoutError("missing device: " + key)


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build():
    with open("/dev/console", "w") as console:
        print("B1ATTACH " + cfg["nonce"], file=console, flush=True)
    data = disk("store")
    gold = disk("gold")
    dev = "/dev/" + data["name"]
    if data.get("children") or data["fstype"] or cmd("wipefs", "-n", "--noheadings", dev):
        raise RuntimeError("expected a new blank volume")
    (root,) = [d for d in gold["children"] if d["fstype"] == "ext4" and int(d["size"]) > 3 * 2**30]
    cmd("mkdir", "/mnt/store", "/mnt/gold")
    cmd("mount", "-t", "ext4", "/dev/" + root["name"], "/mnt/gold")
    if not Path("/mnt/gold/etc/os-release").is_file() or Path("/mnt/gold/opt/b1site").exists():
        raise RuntimeError("unexpected root filesystem")
    cmd("mkfs.ext4", "-q", dev)
    cmd("mount", "-o", "nosuid,nodev", dev, "/mnt/store")
    cmd("python3", "-m", "venv", "/opt/buildenv")
    site = Path("/opt/b1site")
    cmd(
        "/opt/buildenv/bin/python",
        "-m",
        "pip",
        "install",
        "--disable-pip-version-check",
        "--no-cache-dir",
        "--no-compile",
        "--target",
        str(site),
        cfg["wheel"],
        "numpy==2.2.6",
        timeout=2100,
    )
    manifest = {str(f.relative_to(site)): digest(f) for f in sorted(site.rglob("*")) if f.is_file()}
    result["packages"] = sorted(f.name for f in site.glob("*.dist-info"))
    result["files"] = len(manifest)
    result["tree"] = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    result["payload_bytes"] = sum((site / f).stat().st_size for f in manifest)
    target = Path("/mnt/gold/opt/b1site")
    if os.statvfs("/mnt/gold").f_bavail * os.statvfs("/mnt/gold").f_frsize < result["payload_bytes"] + 512 * 2**20:
        part = str(int(root["name"].removeprefix(gold["name"]).lstrip("p")))
        cmd("umount", "/mnt/gold")
        cmd("growpart", "/dev/" + gold["name"], part)
        cmd("mount", "-t", "ext4", "/dev/" + root["name"], "/mnt/gold")
        cmd("resize2fs", "/dev/" + root["name"])
    start = time.monotonic()
    cmd("cp", "-a", str(site), str(target))
    cmd("sync", "-f", str(target))
    result["copy_s"] = time.monotonic() - start
    if any(digest(target / name) != value for name, value in manifest.items()):
        raise RuntimeError("golden copy mismatch")
    sq = Path("/mnt/store/site.sqsh")
    start = time.monotonic()
    cmd(
        "mksquashfs",
        str(site),
        str(sq),
        "-comp",
        "zstd",
        "-Xcompression-level",
        "3",
        "-noappend",
        "-no-exports",
        "-no-progress",
        timeout=1200,
    )
    cmd("sync", "-f", str(sq))
    result["pack_s"] = time.monotonic() - start
    result["blob"] = digest(sq)
    result["blob_bytes"] = sq.stat().st_size
    cmd("mkdir", "/mnt/test")
    cmd("mount", "-o", "ro,loop,nosuid,nodev", str(sq), "/mnt/test")
    if any(digest(Path("/mnt/test") / name) != value for name, value in manifest.items()):
        raise RuntimeError("layer copy mismatch")
    for path in ("/mnt/test", "/mnt/store", "/mnt/gold"):
        cmd("umount", path)


def compute():
    start = time.monotonic()
    if cfg["arm"] == "layer":
        store = disk("store")
        dev = "/dev/" + store["name"]
        result["device_ro"] = cmd("blockdev", "--getro", dev)
        stats = Path("/sys/class/block") / store["name"] / "stat"
        cmd("mkdir", "/mnt/store", "/mnt/lower", "/opt/b1site", "/opt/b1upper", "/opt/b1work")
        cmd("mount", "-t", "ext4", "-o", "ro,noload,nodev,nosuid", dev, "/mnt/store")
        if "ro" not in cmd("findmnt", "-no", "OPTIONS", "--mountpoint", "/mnt/store").split(","):
            raise RuntimeError("store not ro")
        sq = Path("/mnt/store/site.sqsh")
        if sq.stat().st_size != cfg["blob_bytes"] or digest(sq) != cfg["blob"]:
            raise RuntimeError("layer digest mismatch")
        cmd("mount", "-t", "squashfs", "-o", "loop,ro,nodev,nosuid", str(sq), "/mnt/lower")
        cmd(
            "mount",
            "-t",
            "overlay",
            "overlay",
            "-o",
            "lowerdir=/mnt/lower,upperdir=/opt/b1upper,workdir=/opt/b1work,nodev,nosuid",
            "/opt/b1site",
        )
    result["setup_s"] = time.monotonic() - start
    begin = time.monotonic()
    stdout = cmd(
        "runuser",
        "-u",
        "nobody",
        "--",
        "env",
        "PYTHONPATH=/opt/b1site",
        "PYTHONNOUSERSITE=1",
        "PYTHONDONTWRITEBYTECODE=1",
        *cfg["argv"],
        timeout=360,
    )
    result["finished_ns"] = time.time_ns()
    result["process_s"] = time.monotonic() - begin
    result["proof"] = json.loads(stdout.splitlines()[-1])["palimpsest_workload"]
    if cfg["arm"] == "layer":
        result["writes"] = [int(stats.read_text().split()[i]) for i in (4, 6, 11, 13)]
        if any(result["writes"]):
            raise RuntimeError("store writes observed")
    result["kernel"] = os.uname().release
    result["boot"] = Path("/proc/sys/kernel/random/boot_id").read_text().strip()


try:
    if cfg["arm"] == "builder":
        build()
    else:
        compute()
    result["ok"] = True
except Exception as error:
    result.update(ok=False, error=type(error).__name__, location=traceback.extract_tb(error.__traceback__)[-1].lineno)
    if isinstance(error, subprocess.CalledProcessError):
        result.update(tool=error.cmd[0], code=error.returncode, detail=error.output[-450:])
    else:
        result["detail"] = str(error)[:200]
with open("/dev/console", "w") as console:
    print("B1RESULT " + base64.b64encode(zlib.compress(json.dumps(result).encode())).decode(), file=console, flush=True)
