"""plan and its output need no cloud. check only reads. prepare and run create billable resources."""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

from . import cold, diskio, gpu, report, reuse, rounds, settings
from .campaign import BOOT_GIB, BUILD_GIB, STEP_S, STORE_GIB, brief
from .cloud import Cloud, Stop

HERE = Path(__file__).resolve().parent
GUESTS = {
    "cold": "cold_guest.py",
    "gpu": "cold_guest.py",
    "rounds": "cold_guest.py",
    "prepare": "cold_guest.py",
    "reuse": "reuse_guest.py",
}
PREPARED = {
    "image",
    "snapshot",
    "store",
    "blob",
    "blob_bytes",
    "trees",
    "guest_sha256",
    "base_image_id",
    "artifact_format",
}


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def provenance(guest):
    """Which code runs: the hash of every module here, the hash of the guest script, and the commit if there is one."""

    def git(*args):
        try:
            return subprocess.check_output(["git", "-C", HERE, *args], text=True, stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.SubprocessError):
            return None

    changes = git("status", "--porcelain", "--", HERE)
    return {
        "guest_sha256": sha256((HERE / guest).read_bytes()),
        "source_sha256": sha256(b"".join(p.name.encode() + p.read_bytes() for p in sorted(HERE.glob("*.py")))),
        "commit": git("rev-parse", "HEAD"),
        "uncommitted": None if changes is None else bool(changes),
    }


@contextlib.contextmanager
def campaign_lock(path):
    """One campaign at a time on this machine."""
    path = path or Path(f"/tmp/palimpsest-image-vs-layer-{os.getuid()}.lock")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
            raise SystemExit("unsafe campaign lock")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another campaign is running") from None
        yield
    finally:
        os.close(fd)


@contextlib.contextmanager
def stop_signals(cloud):
    """Ctrl-C, SIGTERM or a closed terminal asks the campaign to stop.

    The handler only sets a flag. Raising here could cut off a create call that Nova still completes. A signal that
    was already ignored, such as SIGHUP under nohup, stays ignored.
    """

    def handler(signum, frame):
        first, cloud.stopping = not cloud.stopping, True
        if first:
            with contextlib.suppress(OSError):  # the terminal may be gone
                os.write(2, b"stopping: finishing open calls, then deleting VMs; do not kill this process\n")

    names = [n for n in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP) if signal.getsignal(n) != signal.SIG_IGN]
    before = [signal.signal(name, handler) for name in names]
    try:
        yield
    finally:
        for name, old in zip(names, before, strict=True):
            signal.signal(name, old)


def workload(mode):
    from palimpsest_local.benchmark_scenario_workloads import _python_argv

    return _python_argv(
        "torch-cuda" if mode == "gpu" else "torch-cpu", {"timeout_seconds": 300, "matrix_size": 1024, "iterations": 10}
    )


def check_prepared(cloud, art):
    """Read-only: is every artifact of an earlier `prepare` still there and unchanged? Returns the problems."""
    if missing := PREPARED - set(art):
        return [f"prepared.json lacks {sorted(missing)}"]
    problems = []
    if len(set(art["trees"])) != 1:
        problems.append("the image and the layer do not contain the same files")
    if art["artifact_format"] != cold.ARTIFACT_FORMAT:  # a guest that only measures differently may still use them
        problems.append("the artifacts were built in another format")
    if art["base_image_id"] != cloud.settings.base_image_id:
        problems.append("the base image differs from the one the artifacts were built on")
    store, image = cloud.c.block_storage, cloud.c.image
    expected = (
        ("image", image.get_image, lambda x: (x.status, x.size) == ("active", BOOT_GIB * 2**30)),
        ("snapshot", store.get_snapshot, lambda x: (x.status, x.volume_id) == ("available", art["store"])),
        ("store", store.get_volume, lambda x: (x.size, str(x.metadata.get("readonly")).lower()) == (STORE_GIB, "true")),
    )
    for name, get, good in expected:
        try:
            if not good(get(art[name])):
                problems.append(f"{name} changed")
        except Exception as error:
            gone = "NotFound" in type(error).__name__
            problems.append(f"{name} is gone" if gone else f"{name} could not be read: {brief(error, 200)}")
    return problems


def prepare(run):
    """Build the golden image and the layer that `rounds` deploys, and keep them."""
    layer, golden = {}, {}
    run.admit(3600 + STEP_S, builders=1, consumers=0, volumes=3, gib=BUILD_GIB + BOOT_GIB + 2 * STORE_GIB, snapshots=1)
    for name, art in (("layer", layer), ("golden", golden)):
        run.make(f"prepared-{name}", name, art, {})
        run.cloud.delete_volume(art["boot"])
    try:
        for iid in set(run.cloud.owned_images("prepared-golden")) - {golden["image"]}:  # a failed first upload
            run.cloud.delete_image(iid, "prepared-golden")
    except Exception as error:  # the artifacts are ready; `remaining` lists the extra image
        run.rec("leaked", id="prepared-golden", error=brief(error, 300))
    return {"image": golden["image"], "golden_volume": golden["target"], "store": layer["target"],
            "trees": [layer["tree"], golden["tree"]], **{k: layer[k] for k in ("snapshot", "blob", "blob_bytes")}}  # fmt: skip


def specs_of(args):
    if args.campaign in ("cold", "gpu"):
        return cold.plan(args.reps, args.arms, args.start)
    if args.campaign == "reuse":
        return reuse.plan(args.reps, args.start, args.arms, args.jobs)
    return rounds.plan(args.reps, args.sizes, args.start, args.start_pair)


def peak(args):
    return {
        "cold": getattr(args, "vms", 0),
        "gpu": 1,
        "reuse": max(reuse.VARIANTS, *getattr(args, "jobs", [1])),
        "rounds": max(getattr(args, "sizes", [0])),
    }[args.campaign]


@contextlib.contextmanager
def watch_storage(cloud, path, interval=30):
    """Note the Ceph state every `interval` seconds, so that runs during a storage problem can be marked later."""
    done = threading.Event()

    def watch():
        with path.open("a") as stream:
            while not done.is_set():
                row = {"time": time.time()}
                try:
                    row.update(cloud.storage_state())
                except Exception as error:
                    row["error"] = brief(error, 200)
                print(json.dumps(row), file=stream, flush=True)
                done.wait(interval)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        yield
    finally:
        done.set()
        thread.join(60)


def finish(run, mode, args, site, code):
    """Run the campaign, then always delete every VM of this run and record what remains."""
    status, left = "failed", None
    try:
        if mode == "prepare":
            made = {**prepare(run), "base_image_id": site.base_image_id, "guest_sha256": code["guest_sha256"],
                    "artifact_format": cold.ARTIFACT_FORMAT}  # fmt: skip
            (args.output / "prepared.json").write_text(json.dumps(made, indent=1))
            status = "complete"
        else:
            status = run.run(specs_of(args))
        if run.cloud.stopping:
            raise Stop("interrupted")
    except Stop as error:
        status = "interrupted" if run.cloud.stopping else "stopped"
        run.rec("stopped", error=brief(error, 600))
        raise SystemExit(f"stopped: {error}") from None
    except BaseException as error:
        run.rec("stopped", error=brief(error, 600))
        raise
    finally:
        run.cloud.stopping = True
        try:
            left = run.sweep()
        finally:
            state = {"status": status if left == [] else "vms_left", "marker": run.cloud.marker, "servers": left}
            (args.output / "state.json").write_text(json.dumps({**state, "finished": time.time()}))
            if left != []:
                print(f"VMs may still run, delete them by hand: {left}, marker {run.cloud.marker}", file=sys.stderr)
    if left:
        raise SystemExit(1)


def execute(args, site):
    """Run one campaign or `prepare` in a new private output directory."""
    mode = args.campaign if args.command == "run" else "prepare"
    if mode == "gpu":
        try:
            site = site.for_gpu()
        except ValueError as error:
            raise SystemExit(str(error)) from None
    now = time.time()
    end = now + args.hours * 3600
    try:
        site.check_window(now, end)
    except ValueError as error:
        raise SystemExit(str(error)) from None
    code = provenance(GUESTS[mode])
    os.umask(0o077)
    with campaign_lock(site.lock_file):
        cloud = Cloud(site, "bs-" + uuid.uuid4().hex[:12])
        common = {
            "end": end,
            "guest": (HERE / GUESTS[mode]).read_text(),
            "base_image": site.base_image_id,
            "argv": workload(mode),
        }
        if mode == "rounds":
            art = json.loads(args.prepared.read_text())
            if problems := check_prepared(cloud, art):
                raise SystemExit("; ".join(problems))
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.mkdir(mode=0o700)
        if mode == "reuse":
            run = reuse.Reuse(cloud, args.output, **common)
        elif mode == "gpu":
            run = gpu.Gpu(cloud, args.output, **common)
        elif mode == "rounds":
            run = rounds.Rounds(cloud, args.output, prepared=art, **common)
        else:
            run = cold.Cold(cloud, args.output, consumers=getattr(args, "vms", 0), **common)
        inputs = {k: v for k, v in vars(args).items() if k not in ("config", "output", "prepared", "command")}
        code["workload_sha256"] = sha256(json.dumps(common["argv"]).encode())
        if mode == "rounds":
            inputs["prepared"] = art
            code["artifacts_guest_sha256"] = art["guest_sha256"]  # built by; `guest_sha256` is what runs now
        run.rec("begin", mode=mode, inputs=inputs, settings_sha256=site.fingerprint(), **code)
        with stop_signals(cloud), watch_storage(cloud, args.output / "storage.jsonl"):
            finish(run, mode, args, site, code)
    return 0


def positive(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def index(text):
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return value


def parser():
    top = argparse.ArgumentParser(prog="image_vs_layer", description=__doc__)
    commands = top.add_subparsers(dest="command", required=True)
    for command, text in (
        ("plan", "print the order of the measurements"),
        ("run", "run one campaign"),
    ):
        campaigns = commands.add_parser(command, help=text).add_subparsers(dest="campaign", required=True)
        for name, module in (("cold", cold), ("gpu", gpu), ("reuse", reuse), ("rounds", rounds)):
            p = campaigns.add_parser(name, help=module.__doc__.split("\n")[0])
            p.add_argument("--reps", type=positive, required=True, help="repetitions, or rounds for `rounds`")
            if name == "cold":
                p.add_argument("--vms", type=positive, default=4, help="VMs started together per repetition")
                p.add_argument("--arms", nargs="+", choices=cold.ARMS, default=list(cold.DEFAULT_ARMS))
            if name == "gpu":
                p.add_argument("--arms", nargs="+", choices=gpu.ARMS, default=list(gpu.ARMS))
            if name == "rounds":
                p.add_argument("--sizes", nargs="+", type=positive, default=[1, 2, 4, 10, 20])
                p.add_argument("--start-pair", type=index, default=0, help="finished pairs of the first round")
            if name == "reuse":
                p.add_argument("--arms", nargs="+", choices=reuse.ARMS, default=list(reuse.ARMS))
                p.add_argument("--jobs", nargs="+", type=positive, default=[1], help="builds that run together")
            p.add_argument("--start", type=index, default=0, help="first repetition, to continue a campaign")
            if command == "run":
                _live(p)
                if name == "rounds":
                    p.add_argument("--prepared", type=Path, required=True, help="prepared.json written by `prepare`")
    _live(commands.add_parser("prepare", help="build and keep the artifacts that `rounds` deploys"))
    p = commands.add_parser("report", help="summarize finished `cold` or `gpu` runs; needs no cloud")
    p.add_argument("runs", nargs="+", type=Path, help="output directories of one campaign, in order")
    p = commands.add_parser("io", help="disk I/O tables of finished `rounds` runs as CSV; needs no cloud")
    p.add_argument("runs", nargs="+", type=Path, help="output directories of one campaign")
    p.add_argument("--output", type=Path, required=True, help="new directory for batches.csv and vms.csv")
    p = commands.add_parser("check", help="read-only: are the prepared artifacts still there?")
    p.add_argument("--config", type=Path, required=True)
    p.add_argument("--prepared", type=Path, required=True)
    return top


def _live(p):
    p.add_argument("--config", type=Path, required=True, help="private site settings (JSON)")
    p.add_argument("--output", type=Path, required=True, help="new directory for the ledger")
    p.add_argument("--hours", type=float, required=True, help="approved length of this run")


def main(argv):
    args = parser().parse_args(argv)
    for name in ("arms", "sizes", "jobs"):
        if len(set(getattr(args, name, []))) < len(getattr(args, name, [])):
            raise SystemExit(f"--{name} names a value twice")
    if args.command in ("plan", "run") and not specs_of(args):
        raise SystemExit("nothing to measure: --start is past the last repetition")
    if args.command == "plan":
        specs = specs_of(args)
        print(json.dumps({"campaign": args.campaign, "peak_vms": peak(args), "steps": len(specs), "order": specs}))
        return 0
    if args.command == "report":
        print(report.render(args.runs))
        return 0
    if args.command == "io":
        print(json.dumps(diskio.export(args.runs, args.output)))
        return 0
    site = settings.load(args.config)
    if args.command == "check":
        art = json.loads(args.prepared.read_text())
        problems = check_prepared(Cloud(site, "check"), art)
        print(json.dumps({"ok": not problems, "problems": problems}))
        return bool(problems)
    if args.command == "run" and peak(args) > site.max_vms:
        raise SystemExit(f"needs {peak(args)} simultaneous VMs, approved {site.max_vms}")
    return execute(args, site)
