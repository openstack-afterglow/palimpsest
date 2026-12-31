"""Guest side of reuse.py: build one artifact, or run the model computation. No credentials, no SSH."""

import base64
import hashlib
import json
import random
import shutil
import subprocess
import time
import traceback
import zlib
from pathlib import Path

cfg = json.loads(Path("/opt/b1-input.json").read_text())
result = {"nonce": cfg["nonce"], "arm": cfg["arm"], "phases": {}}
SITE, MODEL, CHUNK = "/opt/b1site", "/opt/b1model", 2**20
PROGRAM = """
import json, sys, numpy, torch
torch.set_num_threads(1)
x = torch.from_numpy(numpy.fromfile(sys.argv[1] + "/weights.bin", dtype=numpy.uint8))
m = x[:1024 * 1024].reshape(1024, 1024).to(torch.float64)
print(json.dumps({"torch": torch.__version__, "numpy": numpy.__version__, "bytes": x.numel(),
                  "sum": sum(int(c.sum(dtype=torch.int64)) for c in x.split(2**20)), "matmul": int((m @ torch.ones(1024, 1, dtype=torch.float64)).sum())}))
"""


def cmd(*args, timeout=900):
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
            if row["type"] != "disk" or int(row["size"]) != gib * 2**30:
                raise RuntimeError("unexpected device")
            if any(any(x["mountpoints"]) for x in [row, *row.get("children", [])]):
                raise RuntimeError("device already mounted")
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


def digest(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def console(line):
    with open("/dev/console", "w") as f:
        print(line, file=f, flush=True)


def pip(target, *what):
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
            target,
            *what,
            timeout=2100,
        )


def model(target):
    """Seeded synthetic weights: incompressible like real weights, reproducible, different for every variant version."""
    with phase("model"):
        shutil.rmtree(target, ignore_errors=True)
        Path(target).mkdir(parents=True)
        rng, total, first = random.Random(cfg["model_seed"]), 0, None
        with open(target + "/weights.bin", "wb") as f:
            for _ in range(cfg["model_mib"]):
                block = rng.randbytes(CHUNK)
                f.write(block)
                n = sum(block)
                first = n if first is None else first
                total += n
    result["expect"] = {"bytes": cfg["model_mib"] * CHUNK, "sum": total, "matmul": first}


def pack(source):
    dev, sq = "/dev/" + disk(cfg["target"], cfg["target_gib"])["name"], "/mnt/store/layer.sqsh"
    if cmd("wipefs", "-n", "--noheadings", dev):
        raise RuntimeError("expected a blank volume")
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


def open_golden(fresh):
    gold, root = golden_root(cfg["target"], cfg["target_gib"])
    cmd("mkdir", "-p", "/mnt/gold")
    if fresh:
        cmd("growpart", "/dev/" + gold["name"], str(int(root["name"].removeprefix(gold["name"]).lstrip("p"))))
        cmd("udevadm", "settle", "--timeout=30")
    cmd("mount", "-t", "ext4", "/dev/" + root["name"], "/mnt/gold")
    if fresh:
        cmd("resize2fs", "/dev/" + root["name"])
    if Path("/mnt/gold" + SITE).exists() == fresh:
        raise RuntimeError("golden root is not in the expected state")


def close_golden():
    with phase("sync"):
        cmd("sync", "-f", "/mnt/gold")
        cmd("umount", "/mnt/gold")


def build():
    arm = cfg["arm"]
    if arm == "build-base":
        pip(SITE, cfg["wheel"], cfg["numpy"])
        pack(SITE)
    elif arm == "build-variant":
        model(MODEL)
        pack(MODEL)
    elif arm == "build-golden":
        open_golden(True)
        pip("/mnt/gold" + SITE, cfg["wheel"], cfg["numpy"])
        model("/mnt/gold" + MODEL)
        close_golden()
    elif arm == "patch-model":
        open_golden(False)
        model("/mnt/gold" + MODEL)
        close_golden()
    elif arm == "patch-common":
        open_golden(False)
        for old in Path("/mnt/gold" + SITE).glob("numpy*"):
            shutil.rmtree(old)
        pip("/mnt/gold" + SITE, cfg["numpy"])
        close_golden()
    else:
        raise RuntimeError("unknown build")


def run():
    with phase("setup"):
        if cfg["arm"] == "run-layer":
            for name, target in (("base", SITE), ("variant", MODEL)):
                layer = cfg[name]
                dev, at = "/dev/" + disk(layer["store"], layer["gib"])["name"], "/mnt/" + name
                cmd("mkdir", "-p", at, at + "-lower", target, f"/opt/up-{name}", f"/opt/wk-{name}")
                cmd("mount", "-t", "ext4", "-o", "ro,noload,nodev,nosuid", dev, at)
                sq = Path(at + "/layer.sqsh")
                with phase("verify_" + name):
                    if sq.stat().st_size != layer["blob_bytes"] or digest(sq) != layer["blob"]:
                        raise RuntimeError("layer digest mismatch")
                cmd("mount", "-t", "squashfs", "-o", "loop,ro,nodev,nosuid", str(sq), at + "-lower")
                cmd(
                    "mount",
                    "-t",
                    "overlay",
                    "overlay",
                    "-o",
                    f"lowerdir={at}-lower,upperdir=/opt/up-{name},workdir=/opt/wk-{name},nodev,nosuid",
                    target,
                )
    with phase("process"):
        out = cmd(
            "runuser",
            "-u",
            "nobody",
            "--",
            "env",
            "PYTHONPATH=" + SITE,
            "PYTHONNOUSERSITE=1",
            "PYTHONDONTWRITEBYTECODE=1",
            "python3",
            "-W",
            "ignore",
            "-c",
            PROGRAM,
            MODEL,
        )
    result["proof"] = json.loads(out.splitlines()[-1])


def main():
    try:
        if cfg["arm"].startswith("run-"):
            run()
        else:
            console("B1ATTACH " + cfg["nonce"])
            build()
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
