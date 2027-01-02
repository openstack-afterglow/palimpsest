"""Guest side of cold.py: one builder action or one consumer computation. No credentials, no SSH."""

import base64
import hashlib
import importlib.metadata
import json
import subprocess
import time
import traceback
import zlib
from pathlib import Path

cfg = json.loads(Path("/opt/b1-input.json").read_text())
result = {"nonce": cfg["nonce"], "arm": cfg["arm"], "phases": {}}
SITE = "/opt/b1site"
IMAGE_ENV = [
    "PATH=/opt/conda/bin:/usr/local/bin:/usr/bin:/bin",
    "LD_LIBRARY_PATH=/usr/local/nvidia/lib:/usr/local/nvidia/lib64",
    "HOME=/tmp",
    "PYTHONDONTWRITEBYTECODE=1",
]


def cmd(*args, timeout=600):
    return subprocess.check_output(args, text=True, timeout=timeout, stderr=subprocess.STDOUT).strip()


class phase:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.t = time.monotonic()

    def __exit__(self, *a):
        result["phases"][self.name] = round(time.monotonic() - self.t, 3)


def disk(vid, gib):
    short = {vid, vid[:20], vid.replace("-", "")[:20], vid.replace("-", "")}
    for _ in range(150):
        found = json.loads(cmd("lsblk", "-Jb", "-o", "NAME,TYPE,SIZE,SERIAL,MOUNTPOINTS,FSTYPE"))["blockdevices"]
        rows = [d for d in found if d["serial"] in short]
        if rows:
            (row,) = rows
            mounted = any(any(x["mountpoints"]) for x in [row, *row.get("children", [])])
            if row["type"] != "disk" or int(row["size"]) != gib * 2**30 or mounted:
                raise RuntimeError("unexpected device")
            return row
        time.sleep(2)
    raise TimeoutError("missing device")


def golden_root(vid, gib):
    """A just-attached disk shows its partitions before udev has probed their filesystems; wait for the probe."""
    for _ in range(60):
        subprocess.run(["udevadm", "settle", "--timeout=10"], check=False)
        gold = disk(vid, gib)
        roots = [d for d in gold.get("children", []) if d["fstype"] == "ext4" and int(d["size"]) > 2 * 2**30]
        if len(roots) == 1:
            return gold, roots[0]
        time.sleep(1)
    raise RuntimeError("golden root filesystem not found")


def counters():
    """Cumulative counters since boot of the disks that the runner named, found by volume ID."""
    found = json.loads(cmd("lsblk", "-J", "-d", "-o", "NAME,SERIAL"))["blockdevices"]
    stats = {f[2]: f for f in (line.split() for line in Path("/proc/diskstats").read_text().splitlines())}
    disks = {}
    for role, vid in cfg["disks"].items():
        plain = vid.replace("-", "")
        names = [d["name"] for d in found if d["serial"] in {vid, vid[:20], plain[:20], plain}]
        if len(names) == 1 and names[0] in stats:
            f = stats[names[0]]
            disks[role] = {
                "read_ios": int(f[3]),
                "read_bytes": int(f[5]) * 512,
                "write_ios": int(f[7]),
                "write_bytes": int(f[9]) * 512,
                "io_ms": int(f[12]),
            }
    return {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(), "disks": disks}


def note_counters(when):
    """A side observation: if it fails, the computation still counts."""
    if "disks" in cfg:
        try:
            result.setdefault("io", {})[when] = counters()
        except Exception as error:
            result["io"] = {"error": f"{type(error).__name__}: {error}"[:200]}


def digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def console(line):
    with open("/dev/console", "w") as f:
        print(line, file=f, flush=True)


def install():
    """Empty-cache install: fresh VM, --no-cache-dir. Same wheel and NumPy for every arm that uses it."""
    pins = Path("/opt/b1-constraints.txt")  # versions that an earlier installation of the campaign resolved
    pins.write_text("".join(p + "\n" for p in cfg.get("pins", ()) if not p.startswith("torch==")))
    with phase("pip_install"):
        cmd("python3", "-m", "venv", "/opt/buildenv")
        cmd(
            "/opt/buildenv/bin/python",
            "-m",
            "pip",
            "install",
            "--disable-pip-version-check",
            "--no-cache-dir",
            "--no-compile",
            "--target",
            SITE,
            cfg["wheel"],
            "numpy==2.2.6",
            "--constraint",
            str(pins),
            timeout=2100,
        )
    found = importlib.metadata.distributions(path=[SITE])
    result["packages"] = sorted(f"{d.metadata['Name'].lower()}=={d.version}" for d in found)


def describe():
    """Hash every installed file. Only builders do this: it takes long and is no part of a direct installation."""
    files = [f for f in sorted(Path(SITE).rglob("*")) if f.is_file()]
    result["payload_bytes"] = sum(f.stat().st_size for f in files)
    names = {str(f.relative_to(SITE)): digest(f) for f in files}
    result["tree"] = hashlib.sha256(json.dumps(names, sort_keys=True).encode()).hexdigest()


def pack(source):
    dev = "/dev/" + disk(cfg["target"], cfg["target_gib"])["name"]
    if cmd("wipefs", "-n", "--noheadings", dev):
        raise RuntimeError("expected a blank volume")
    sq = "/mnt/store/site.sqsh"
    with phase("pack"):
        cmd("mkfs.ext4", "-q", dev)
        cmd("mkdir", "-p", "/mnt/store")
        cmd("mount", "-o", "nosuid,nodev", dev, "/mnt/store")
        cmd(
            "mksquashfs",
            source,
            sq,
            "-comp",
            "zstd",
            "-Xcompression-level",
            "3",
            "-noappend",
            "-no-exports",
            "-no-progress",
            timeout=2400,
        )
        cmd("sync", "-f", sq)
    result["blob"], result["blob_bytes"] = digest(sq), Path(sq).stat().st_size
    cmd("umount", "/mnt/store")


def build_golden():
    gold, root = golden_root(cfg["target"], cfg["target_gib"])
    with phase("copy"):
        cmd("mkdir", "-p", "/mnt/gold")
        cmd("growpart", "/dev/" + gold["name"], str(int(root["name"].removeprefix(gold["name"]).lstrip("p"))))
        cmd("udevadm", "settle", "--timeout=30")
        cmd("mount", "-t", "ext4", "/dev/" + root["name"], "/mnt/gold")
        cmd("resize2fs", "/dev/" + root["name"])
        if Path("/mnt/gold" + SITE).exists():
            raise RuntimeError("golden root is not fresh")
        cmd("cp", "-a", SITE, "/mnt/gold" + SITE, timeout=1200)
        cmd("sync", "-f", "/mnt/gold" + SITE)
    cmd("umount", "/mnt/gold")


def fetch_docker_layers():
    with phase("layer_download"):
        cmd("skopeo", "copy", "--quiet", "docker://" + cfg["ref"], "oci:/var/tmp/img:t", timeout=2400)
    result["download_bytes"] = sum(f.stat().st_size for f in Path("/var/tmp/img/blobs").rglob("*") if f.is_file())
    with phase("layer_unpack"):
        cmd("umoci", "unpack", "--image", "/var/tmp/img:t", "/var/tmp/bundle", timeout=2400)
    return "/var/tmp/bundle/rootfs"


def mount_layer(target):
    dev = "/dev/" + disk(cfg["store"], cfg["store_gib"])["name"]
    cmd("mkdir", "-p", "/mnt/store", "/mnt/lower", target, "/opt/b1upper", "/opt/b1work")
    cmd("mount", "-t", "ext4", "-o", "ro,noload,nodev,nosuid", dev, "/mnt/store")
    sq = Path("/mnt/store/site.sqsh")
    with phase("verify_layer"):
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
        target,
    )


def compute():
    arm, argv = cfg["arm"], cfg["argv"]
    with phase("setup"):
        if arm == "direct":
            install()
        elif arm == "layer":
            mount_layer(SITE)
        elif arm == "docker-layer":
            mount_layer("/opt/root")
            cmd("mount", "-t", "proc", "proc", "/opt/root/proc")
            cmd("mount", "--rbind", "/sys", "/opt/root/sys")
            cmd("mount", "--rbind", "/dev", "/opt/root/dev")
        elif arm == "docker-pull":
            with phase("docker_pull"):
                cmd("docker", "pull", "--quiet", cfg["ref"], timeout=2400)
    if arm in ("golden", "layer", "direct"):
        run = [
            "runuser",
            "-u",
            "nobody",
            "--",
            "env",
            "PYTHONPATH=" + SITE,
            "PYTHONNOUSERSITE=1",
            "PYTHONDONTWRITEBYTECODE=1",
            *argv,
        ]
    elif arm == "docker-layer":
        run = ["chroot", "--userspec=65534:65534", "/opt/root", "/usr/bin/env", *IMAGE_ENV, *argv]
    else:
        run = ["docker", "run", "--rm", "--network", "none", "--user", "65534:65534", cfg["ref"], *argv]
    note_counters("before")
    with phase("process"):
        out = cmd(*run, timeout=600)
    note_counters("after")
    result["proof"] = json.loads(out.splitlines()[-1])["palimpsest_workload"]
    result["proof"].pop("iteration_seconds", None)


def main():
    try:
        arm = cfg["arm"]
        if arm.startswith("build-"):
            console("B1ATTACH " + cfg["nonce"])
            if arm == "build-docker-layer":
                pack(fetch_docker_layers())
            else:
                install()
                describe()
                if arm == "build-golden":
                    build_golden()
                else:
                    pack(SITE)
        elif arm == "probe-gpu":
            query = "--query-gpu=name,driver_version,memory.total"
            result["driver"] = cmd("nvidia-smi", query, "--format=csv,noheader", timeout=120)
        else:
            compute()
        result["ok"] = True
    except Exception as error:
        line = traceback.extract_tb(error.__traceback__)[-1].lineno
        result.update(ok=False, error=type(error).__name__, line=line, detail=str(error)[:200])
        if isinstance(error, subprocess.CalledProcessError):
            result.update(tool=error.cmd[0], detail=(error.output or "")[-450:])
    line = "B1RESULT " + base64.b64encode(zlib.compress(json.dumps(result).encode())).decode()
    for _ in range(3):  # the serial console can drop characters; the reader takes the first intact copy
        console(line)
        time.sleep(2)


if __name__ == "__main__":
    main()
