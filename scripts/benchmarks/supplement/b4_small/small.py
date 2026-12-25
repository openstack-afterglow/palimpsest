"""Small-flavor (1 vCPU / 2 GiB) B4 variant, reported separately from the 8 vCPU design.

Imports the pinned harness unchanged. Reuses the artifacts prepared by b4-20261218 (golden image, read-only
layer store and its snapshot), so no builder and no Glance upload. Consumers get their own marker: cleanup can
only see resources created by this run, never the prepared artifacts.
Usage: small.py plan|run OUT SIZES ROUNDS   (e.g. run stage4 4 1)
"""
import fcntl, json, os, random, runpy, stat, sys, time, uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent
EXP = Path.home() / "code/supplement-20261215"
sys.path.insert(0, str(Path.home() / ".cache/plm-worktrees/exp-supplement/scripts/benchmarks/supplement"))
LOCK = Path("/private/tmp/palimpsest-cohort-0343-window.lock")
FLAVOR, RAM_MIB = "d9d3f14e-323a-4415-a151-91c3e9d7bb3b", 2048  # cpu.1c_2g
import b4_concurrent as b4  # noqa: E402

b4.CORES_PER_VM = 1
b4.HARD_VM_LIMIT = 20  # owner approved 10 then 20 simultaneous small VMs on 2026-12-22; the pinned harness keeps 8


def prepared():
    rows = [json.loads(x) for x in (EXP / "b4-20261218/campaign/ledger.jsonl").read_text().splitlines()]
    one = lambda **k: next(r for r in rows if all(r.get(a) == v for a, v in k.items()))  # noqa: E731
    assert one(event="prepared")["bytes"] == 20 * 2**30
    return {"guest": one(event="begin")["guest"], "build": one(event="guest", arm="builder"), "image": one(event="upload")["id"],
            "store": one(event="volume", key="store")["id"], "snapshot": one(event="snapshot")["id"]}


def schedule(sizes, rounds):
    out = []
    for rnd in range(rounds):
        for path in (b4.PATHS if rnd % 2 == 0 else b4.PATHS[::-1]):
            order = list(sizes)
            random.Random(f"{b4.SEED}:small:{rnd}:{path}").shuffle(order)
            out += [{"round": rnd, "path": path, "c": c, "state": s} for c in order for s in ("first", "repeat")]
    return out


class SmallCloud(b4.SdkCloud):
    def preflight(self, cores, volumes):
        quota = self.c.compute.get_quota_set(self.c.current_project_id, usage=True)
        if quota["ram"] >= 0 and quota["ram"] - quota.usage["ram"] < cores * RAM_MIB:
            raise b4.Stop("quota not available: ram")
        return super().preflight(cores, volumes)


def lock():
    fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o600:
        raise SystemExit("unsafe cohort lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)  # raises if another campaign runs
    except BaseException:
        os.close(fd)  # a caller that polls would otherwise run out of file descriptors
        raise
    return fd


def main(argv):
    mode, out, sizes, rounds = argv[0], ROOT / argv[1], [int(x) for x in argv[2].split(",")], int(argv[3])
    batches, art = schedule(sizes, rounds), prepared()
    if max(sizes) > b4.HARD_VM_LIMIT:
        raise SystemExit("above the approved simultaneous-VM limit")
    if mode == "plan":
        print(json.dumps({"requirement": b4.requirement(batches), "artifacts": {k: v for k, v in art.items() if k != "build"},
                          "blob_bytes": art["build"]["blob_bytes"], "batches": batches}, indent=1))
        return 0
    os.umask(0o077)
    fd = lock()
    now = time.time()
    end = now + 4 * 3600
    runpy.run_path(str(EXP / "b4-20261221b/run.py"), run_name="b4run")["c8_approval_overlap"](now, end)
    import hashlib
    import torch_pair as bench
    from palimpsest_local.benchmark_scenario_workloads import _python_argv

    if hashlib.sha256(bench.GUEST).hexdigest() != art["guest"].removeprefix("sha256:"):
        raise SystemExit("guest script differs from the one that prepared the artifacts")
    bench.CPU = FLAVOR  # consumers only; this process never launches a builder
    out.mkdir(mode=0o700)
    marker = "bs-" + uuid.uuid4().hex[:12]
    cloud = SmallCloud(marker, auth_warnings=bench.CPU_AUTH_WARNINGS)
    c = cloud.c
    image, snap, store = c.image.get_image(art["image"]), c.block_storage.get_snapshot(art["snapshot"]), c.block_storage.get_volume(art["store"])
    flavor = c.compute.get_flavor(FLAVOR)
    if (image.status, image.size, snap.status, snap.volume_id, str(store.metadata.get("readonly")).lower(), flavor.vcpus, flavor.ram) != (
            "active", 20 * 2**30, "available", art["store"], "true", 1, RAM_MIB):
        raise SystemExit("prepared artifacts or flavor changed")
    args = _python_argv("torch-cpu", {"timeout_seconds": 300, "matrix_size": 1024, "iterations": 10})
    orch = b4.Orchestrator(cloud, out / "ledger.jsonl", end=end, marker=marker, argv=args, build=art["build"], template_store=art["store"],
                           golden_image=art["image"], base_image=bench.BASE, guest=bench.GUEST.decode(), store_snapshot=art["snapshot"])
    orch.rec("begin", flavor=flavor.name, sizes=sizes, rounds=rounds, artifacts_from="b4-20261218",
             note="first/repeat use artifacts already read on 2026-12-19; host/OSD cache state unknown")
    status = "failed"
    try:
        orch.run(batches)
        orch.cleanup()
        status = "complete"
    except BaseException as error:
        orch.rec("stopped", error=f"{type(error).__name__}: {error}"[:600])
        servers, volumes, _ = cloud.list_owned()
        for server in servers:  # same policy as the harness: delete VMs, keep volumes for troubleshooting
            cloud.delete_server(server)
        orch.rec("retained_after_failure", deleted_servers=servers, volumes=volumes)
        raise
    finally:
        (out / "state.json").write_text(json.dumps({"status": status, "marker": marker, "finished": time.time()}))
        os.close(fd)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
