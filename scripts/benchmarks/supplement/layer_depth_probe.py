"""Guest probe: runtime I/O overhead versus the number of stacked read-only layers.

Runs as root inside a disposable Ubuntu guest (stdlib only, needs squashfs-tools).
The same real file tree (default /usr of the guest image) is split into L
SquashFS layers by a stable path hash, the layers are stored on the attached
data volume (/mnt/store, Cinder/Ceph RBD), mounted read-only through loop
devices and stacked with OverlayFS exactly as Palimpsest does (lower layers
read-only, private upper/work on the boot disk).

Per configuration and repetition, after dropping the guest page cache:
  * mount time (losetup+squashfs mounts and the overlay mount)
  * cold metadata walk (os.walk + lstat of every entry)
  * cold random open+4KiB read latency for a fixed random file sample
  * cold full read of every regular file (bytes/s)
  * cold `python3 -c import ...` inside a chroot whose /usr is the merged tree
  * warm metadata walk (second pass, page cache retained)
Baselines: L=0 is the original ext4 tree (no SquashFS, no overlay).

Limits: drop_caches clears only the guest cache; host/librbd/Ceph caches are
not controlled.  Results describe this guest image tree on this volume path.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

IMPORTS = "import json,asyncio,email.mime.multipart,http.client,sqlite3,xml.etree.ElementTree,unittest,decimal,ssl,urllib.request,logging.handlers,argparse,csv,zipfile,tarfile"


def sh(*args: str, **kw) -> str:
    return subprocess.run(args, check=True, capture_output=True, text=True, **kw).stdout


def mark(name: str) -> None:
    with open("/dev/console", "w") as console:
        console.write(f"PB-MARK {name} {time.time_ns()}\n")


def drop_caches() -> None:
    os.sync()
    Path("/proc/sys/vm/drop_caches").write_text("3\n")


def walk(root: Path) -> tuple[int, int]:
    entries = files = 0
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            st = os.lstat(os.path.join(dirpath, name))
            entries += 1
            files += (st.st_mode & 0o170000) == 0o100000
    return entries, files


def read_all(root: Path, rel_files: list[str]) -> int:
    total = 0
    for rel in rel_files:
        with open(root / rel, "rb", buffering=0) as stream:
            while chunk := stream.read(1 << 20):
                total += len(chunk)
    return total


def sample_latency(root: Path, sample: list[str]) -> list[float]:
    out = []
    for rel in sample:
        t = time.perf_counter()
        with open(root / rel, "rb", buffering=0) as stream:
            stream.read(4096)
        out.append((time.perf_counter() - t) * 1e6)
    return out


def pct(values: list[float], q: float) -> float:
    values = sorted(values)
    return values[min(len(values) - 1, int(round(q * (len(values) - 1))))]


def build_layers(source: Path, files: list[str], dirs: list[str], links: list[str], level: int, stage: Path, store: Path) -> dict:
    """Hard-link the tree into `level` staging dirs (same fs as source), then mksquashfs."""
    target = store / f"L{level}"
    target.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    buckets = [stage / f"L{level}" / f"l{i}" for i in range(level)]
    for b in buckets:
        b.mkdir(parents=True)
    owner = lambda rel: int(hashlib.sha1(rel.encode()).hexdigest()[:8], 16) % level  # noqa: E731
    made: set[tuple[int, str]] = set()

    def ensure_parent(idx: int, rel: str) -> None:
        parent = os.path.dirname(rel)
        chain = []
        while parent and (idx, parent) not in made:
            chain.append(parent)
            parent = os.path.dirname(parent)
        for d in reversed(chain):
            dst = buckets[idx] / d
            dst.mkdir()
            st = os.lstat(source / d)
            os.chmod(dst, st.st_mode & 0o7777)
            os.chown(dst, st.st_uid, st.st_gid)
            made.add((idx, d))

    for rel in dirs:  # every directory exists in its owner layer (empty dirs survive)
        ensure_parent(owner(rel), rel + "/x")
    for rel in files:
        idx = owner(rel)
        ensure_parent(idx, rel)
        os.link(source / rel, buckets[idx] / rel)
    for rel in links:
        idx = owner(rel)
        ensure_parent(idx, rel)
        os.symlink(os.readlink(source / rel), buckets[idx] / rel)
    staged = time.monotonic()
    sizes = []
    for i, b in enumerate(buckets):
        image = target / f"l{i}.sqsh"
        sh("mksquashfs", str(b), str(image), "-comp", "zstd", "-Xcompression-level", "3", "-noappend", "-no-exports", "-quiet", "-no-progress")
        sizes.append(image.stat().st_size)
    shutil.rmtree(stage / f"L{level}")
    return {"level": level, "stage_seconds": staged - started, "mksquashfs_seconds": time.monotonic() - staged,
            "layer_bytes_total": sum(sizes), "layer_bytes_max": max(sizes), "layer_bytes_min": min(sizes)}


def mount_stack(level: int, store: Path, base: Path) -> tuple[Path, list[str], float]:
    t = time.monotonic()
    lowers, loops = [], []
    for i in range(level):
        loop = sh("losetup", "--find", "--show", "--read-only", str(store / f"L{level}" / f"l{i}.sqsh")).strip()
        loops.append(loop)
        mnt = base / "l" / str(i)
        mnt.mkdir(parents=True, exist_ok=True)
        sh("mount", "-t", "squashfs", "-o", "ro,nodev,nosuid", loop, str(mnt))
        lowers.append(str(mnt))
    upper, work, merged = base / "upper", base / "work", base / "root" / "usr"
    for p in (upper, work, merged):
        p.mkdir(parents=True, exist_ok=True)
    # Overlay order: the first lowerdir is the top-most layer.
    sh("mount", "-t", "overlay", "overlay", "-o", f"lowerdir={':'.join(reversed(lowers))},upperdir={upper},workdir={work}", str(merged))
    return merged, loops, time.monotonic() - t


def unmount_stack(base: Path, level: int, loops: list[str]) -> None:
    sh("umount", str(base / "root" / "usr"))
    for i in range(level):
        sh("umount", str(base / "l" / str(i)))
    for loop in loops:
        sh("losetup", "-d", loop)
    shutil.rmtree(base)


def chroot_import(root: Path) -> float:
    """Cold python import with the merged tree as /usr of a minimal chroot."""
    for name in ("bin", "sbin", "lib", "lib64"):
        link = root / name
        if not link.exists() and not link.is_symlink():
            link.symlink_to("usr/" + name)
    for name in ("etc", "dev", "proc", "tmp"):
        (root / name).mkdir(exist_ok=True)
    binds = [("/etc", root / "etc"), ("/dev", root / "dev"), ("/proc", root / "proc")]
    for src, dst in binds:
        sh("mount", "--bind", "-o", "ro" if src == "/etc" else "rw", src, str(dst))
    try:
        drop_caches()
        t = time.perf_counter()
        subprocess.run(["chroot", str(root), "/usr/bin/python3", "-I", "-B", "-c", IMPORTS], check=True)
        return time.perf_counter() - t
    finally:
        for _, dst in reversed(binds):
            sh("umount", str(dst))


def measure(root_usr: Path, chroot_root: Path | None, files: list[str], sample: list[str]) -> dict:
    drop_caches()
    t = time.perf_counter()
    entries, regular = walk(root_usr)
    cold_walk = time.perf_counter() - t
    t = time.perf_counter()
    walk(root_usr)
    warm_walk = time.perf_counter() - t
    drop_caches()
    lat = sample_latency(root_usr, sample)
    drop_caches()
    t = time.perf_counter()
    nbytes = read_all(root_usr, files)
    read_s = time.perf_counter() - t
    result = {
        "entries": entries, "regular_files": regular,
        "cold_walk_seconds": cold_walk, "warm_walk_seconds": warm_walk,
        "open_read4k_us_p50": pct(lat, 0.5), "open_read4k_us_p99": pct(lat, 0.99), "open_read4k_us_mean": statistics.fmean(lat),
        "full_read_bytes": nbytes, "full_read_seconds": read_s, "full_read_mib_s": nbytes / read_s / 1048576,
    }
    if chroot_root is not None:
        result["cold_python_import_seconds"] = chroot_import(chroot_root)
    return result


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--source", default="/usr", type=Path)
    ap.add_argument("--levels", default="1,2,4,8,16,32,64,128")
    ap.add_argument("--repetitions", type=int, default=5)
    ap.add_argument("--sample", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=20261215)
    args = ap.parse_args()
    levels = [int(x) for x in args.levels.split(",")]
    store, stage = Path("/mnt/store"), Path("/var/tmp/pb-stage")
    assert store.is_mount(), "data volume not mounted"
    # Package maintenance can change /usr during a long sweep. Both arms use
    # this private copy, including the same isolated interpreter invocation.
    origin = args.source
    baseline = Path("/pbm0")
    baseline.mkdir(mode=0o700)
    args.source = baseline / "usr"
    sh("cp", "-a", str(origin), str(args.source))
    imports = origin == Path("/usr")
    mark("inventory-start")
    files, dirs, links = [], [], []
    for dirpath, dirnames, filenames in os.walk(args.source):
        rel_dir = os.path.relpath(dirpath, args.source)
        for name in dirnames:
            rel = os.path.normpath(os.path.join(rel_dir, name))
            (links if os.path.islink(args.source / rel) else dirs).append(rel)
        for name in filenames:
            rel = os.path.normpath(os.path.join(rel_dir, name))
            st = os.lstat(args.source / rel)
            if (st.st_mode & 0o170000) == 0o100000:
                files.append(rel)
            elif (st.st_mode & 0o170000) == 0o120000:
                links.append(rel)
    files.sort()
    dirs.sort()
    links.sort()
    import fcntl
    try:
        with open("/dev/kvm", "rb+", buffering=0) as kvm:
            api = fcntl.ioctl(kvm, 0xAE00, 0)
            os.close(fcntl.ioctl(kvm, 0xAE01, 0))
            mark(f"kvm-create-api-{api}")
    except OSError as error:
        mark(f"kvm-unavailable-errno-{error.errno}")
    rng = random.Random(args.seed)
    sample = rng.sample(files, min(args.sample, len(files)))
    source_bytes = sum(os.lstat(args.source / f).st_size for f in files)
    env = {
        "kernel": platform.release(), "python": platform.python_version(),
        "mksquashfs": sh("mksquashfs", "-version").splitlines()[0],
        "cpu_count": os.cpu_count(), "mem_total_kib": int(Path("/proc/meminfo").read_text().split()[1]),
        "source": str(origin), "files": len(files), "dirs": len(dirs), "symlinks": len(links),
        "source_bytes": source_bytes, "store": sh("findmnt", "-no", "SOURCE,FSTYPE,OPTIONS", str(store)).strip(),
        "levels": levels, "repetitions": args.repetitions, "sample": len(sample), "seed": args.seed,
    }
    print(json.dumps(env), flush=True)
    mark("build-start")
    builds = [build_layers(args.source, files, dirs, links, level, stage, store) for level in levels]
    mark("build-end")
    runs = []
    configs = [0] + levels
    for rep in range(args.repetitions):
        order = configs[:]
        rng.shuffle(order)
        for level in order:
            mark(f"run-r{rep}-L{level}")
            if level == 0:
                row = measure(args.source, baseline if imports else None, files, sample)
                row["mount_seconds"] = 0.0
            else:
                base = Path(f"/pbm{level}")
                merged, loops, mount_s = mount_stack(level, store, base)
                try:
                    row = measure(merged, base / "root" if imports else None, files, sample)
                    row["mount_seconds"] = mount_s
                finally:
                    unmount_stack(base, level, loops)
            if row["regular_files"] != len(files) or row["full_read_bytes"] != source_bytes:
                raise RuntimeError("merged file count or byte total differs from inventory")
            row.update(level=level, repetition=rep)
            runs.append(row)
            print(json.dumps(row), flush=True)
    mark("runs-end")
    keys = ["mount_seconds", "cold_walk_seconds", "warm_walk_seconds", "open_read4k_us_p50", "open_read4k_us_p99",
            "full_read_mib_s"] + (["cold_python_import_seconds"] if imports else [])
    summary = []
    for level in configs:
        rows = [r for r in runs if r["level"] == level]
        item = {"level": level, "n": len(rows)}
        for k in keys:
            vals = [r[k] for r in rows]
            m = statistics.fmean(vals)
            item[k] = {"median": statistics.median(vals), "mean": m, "min": min(vals), "max": max(vals),
                       "cv": statistics.pstdev(vals) / m if m else 0.0}
        summary.append(item)
    (args.out / "result.json").write_text(json.dumps({"schema": "palimpsest.layer-depth.v1", "environment": env,
                                                     "builds": builds, "runs": runs, "summary": summary}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
