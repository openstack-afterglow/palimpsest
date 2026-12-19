"""Offline orchestration tests for c6_run with fake skopeo/palimpsest executables."""

import json
import stat
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import c6_run  # noqa: E402
import test_c6_static as fx

FAKE_SKOPEO = """#!{python}
import sys, pathlib
sys.path.insert(0, {here!r})
import test_c6_static as fx
args = sys.argv[1:]
ref = [a for a in args if a.startswith('docker://')][0]
dest = [a for a in args if a.startswith('oci-archive:')][0].split(':', 1)[1]
name, digest = ref.rsplit('/', 1)[1].split('@')
if name == 'gone':
    sys.stderr.write('manifest unknown'); sys.exit(1)
base = fx.layer([('bin/', None), ('bin/app', fx.elf())])
import tempfile, shutil, json, tarfile
with tempfile.TemporaryDirectory() as d:
    p = fx.archive(d, [base], ['/bin/app'])
    # rewrite index digest when the test wants a mismatch
    if name == 'mismatch':
        import io
        data = pathlib.Path(p).read_bytes()
    shutil.copy(p, dest)
if name == 'mismatch':
    import tarfile, io
    src = tarfile.open(dest); members = [(m, src.extractfile(m).read() if m.isfile() else None) for m in src.getmembers()]; src.close()
    with tarfile.open(dest, 'w') as out:
        for m, data in members:
            if m.name == 'index.json':
                data = json.dumps({{'manifests': [{{'digest': 'sha256:' + '0' * 64}}]}}).encode(); m.size = len(data)
            out.addfile(m, io.BytesIO(data) if data is not None else None)
"""

FAKE_PALIMPSEST = """#!{python}
import os, sys, time, pathlib, shutil
state = pathlib.Path(os.environ['PALIMPSEST_STATE_HOME'])
runs = state / 'state' / 'runs'
args = sys.argv[1:]
cmd = args[0]
def name_of():
    return args[args.index('--name') + 1]
if cmd == 'run':
    archive = pathlib.Path(args[1]).name.removesuffix('.oci.tar')
    vm = name_of()
    mode = {{'okimg': 'ok', 'badimg': 'bad', 'rejectimg': 'reject', 'svcimg': 'svc', 'stuckimg': 'ok', 'redis': 'probe',
             'slowprep': 'slowprep', 'lateact': 'lateact', 'orphan1': 'orphan', 'orphan2': 'orphan', 'orphan3': 'orphan'}}.get(archive, 'ok')
    if mode == 'reject':
        sys.stderr.write('image validation failed'); sys.exit(2)
    io = runs / vm / 'io'; io.mkdir(parents=True)
    if mode == 'orphan':
        # Preparation failed before the monitor existed; rm cannot remove it.
        (state / ('orphan-' + vm)).write_text('1')
        sys.stderr.write('inspect KVM volume failed'); sys.exit(1)
    if mode in ('slowprep', 'lateact'):
        time.sleep(4)  # still preparing past observe; the client must not be signalled
    (runs / vm / 'monitor-private').mkdir()
    log = io / 'console.log'
    if mode == 'probe':
        log.write_text('boot\\nReady to accept connections\\n'); sys.exit(0)
    log.write_text('guest output\\n')
    if mode == 'lateact':
        time.sleep(1)  # the workload itself needs a moment after a late activation
    if archive == 'stuckimg':
        (state / 'stuck').write_text('1')
    if mode == 'svc':
        time.sleep(60)
    if mode == 'bad':
        sys.stderr.write('guest failed'); sys.exit(7)
    print('hello'); sys.exit(0)
if cmd == 'exec':
    print('PONG'); sys.exit(0)
if cmd == 'stop':
    sys.exit(0)
if cmd == 'rm':
    if (state / 'stuck').exists() or (state / ('orphan-' + args[1])).exists():
        sys.stderr.write('busy'); sys.exit(1)
    shutil.rmtree(runs / args[1], ignore_errors=True); sys.exit(0)
if cmd == 'ps':
    for p in (runs.iterdir() if runs.exists() else []):
        print(p.name)
    sys.exit(0)
sys.exit(9)
"""


def setup(root, names):
    root = Path(root)
    for filename, body in (("skopeo", FAKE_SKOPEO), ("palimpsest", FAKE_PALIMPSEST)):
        path = root / filename
        path.write_text(body.format(python=sys.executable, here=str(Path(__file__).parent)))
        path.chmod(path.stat().st_mode | stat.S_IXUSR)
    with tempfile.TemporaryDirectory() as scratch:
        reference = fx.archive(scratch, [fx.layer([("bin/", None), ("bin/app", fx.elf())])], ["/bin/app"])
        import tarfile

        with tarfile.open(reference) as tar:
            digest = json.load(tar.extractfile("index.json"))["manifests"][0]["digest"]
    pins = {"images": [{"name": n, "status": "pinned", "amd64_digest": digest} for n in names]}
    pins["images"].insert(0, {"name": "nolatest", "status": "unresolved_no_latest_tag", "amd64_digest": None})
    probes = {"redis": {"memory_mib": 512, "readiness": "Ready to accept connections", "exec": ["x"], "expect": "PONG"}}
    return pins, probes


def campaign(root, names, ledger="ledger.jsonl", observe=2):
    pins, probes = setup(root, names)
    (Path(root) / "state").mkdir(exist_ok=True)
    return c6_run.Campaign(
        Path(root) / "work", Path(root) / ledger, pins, probes, palimpsest=str(Path(root) / "palimpsest"),
        skopeo=str(Path(root) / "skopeo"), state_home=Path(root) / "state", observe=observe, run_id="t1",
    )


def results(root, ledger="ledger.jsonl"):
    rows = [json.loads(x) for x in (Path(root) / ledger).read_text().splitlines()]
    return {r["image"]: r for r in rows if r["event"] == "image_result"}


def test_classification_matrix_without_substitution():
    with tempfile.TemporaryDirectory() as d:
        names = ["okimg", "badimg", "rejectimg", "svcimg", "gone", "mismatch", "redis"]
        c = campaign(d, names)
        (Path(d) / "work").mkdir()
        c.execute()
        r = results(d)
        assert r["nolatest"]["status"] == "unresolved_no_latest_tag"
        assert (r["okimg"]["status"], r["okimg"]["static"], r["okimg"]["probe"]) == ("exited_0", "deps_resolved", "probe_not_defined")
        assert (r["badimg"]["status"], r["badimg"]["returncode"]) == ("exited_nonzero", 7)
        assert r["rejectimg"]["status"] == "launch_rejected"
        assert r["svcimg"]["status"] == "running_at_2s"
        assert r["gone"]["status"] == "acquire_failed"
        assert r["mismatch"]["status"] == "acquire_failed" and "mismatch" in r["mismatch"]["detail"]
        assert (r["redis"]["status"], r["redis"]["probe"]) == ("ready", "probe_pass")
        assert not list((Path(d) / "work").glob("*.oci.tar")), "archives must be removed"
        assert not list((Path(d) / "state" / "state" / "runs").glob("*")), "all runs removed"


def test_unverified_cleanup_stops_campaign_and_later_images_are_not_started():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["stuckimg", "okimg"])
        (Path(d) / "work").mkdir()
        try:
            c.execute()
        except c6_run.CampaignStop:
            pass
        else:
            raise AssertionError("campaign continued after unverified cleanup")
        r = results(d)
        assert r["stuckimg"]["status"] == "cleanup_unverified" and "okimg" not in r


def test_client_is_not_signalled_while_the_run_is_still_preparing():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["slowprep"])
        (Path(d) / "work").mkdir()
        c.execute()
        r = results(d)
        # observe=2 s expired during preparation; the client finished on its own.
        assert r["slowprep"]["status"] == "exited_0"
        assert not list((Path(d) / "state" / "state" / "runs").glob("*"))


def test_late_activation_gets_a_full_observe_window():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["lateact"])
        (Path(d) / "work").mkdir()
        c.execute()
        r = results(d)
        # Activation came after observe expired; the 1 s workload still finishes inside
        # the observe window counted from activation.
        assert r["lateact"]["status"] == "exited_0"


def test_pre_monitor_remnants_are_retained_and_capped():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["orphan1", "okimg", "orphan2", "orphan3", "badimg"])
        (Path(d) / "work").mkdir()
        c6_run.time.sleep, real = (lambda s: None), c6_run.time.sleep
        c6_run.MAX_ORPHANS, cap = 3, c6_run.MAX_ORPHANS
        try:
            c.execute()
        except c6_run.CampaignStop as error:
            assert "3 pre-monitor remnants" in str(error)
        else:
            raise AssertionError("third remnant must stop the campaign")
        finally:
            c6_run.time.sleep = real
            c6_run.MAX_ORPHANS = cap
        r = results(d)
        assert r["orphan1"]["status"] == "orphan_preparation_retained"
        assert r["okimg"]["status"] == "exited_0", "a single remnant does not stop later images"
        assert r["orphan3"]["orphans"] == 3 and "badimg" not in r
        remaining = sorted(p.name for p in (Path(d) / "state" / "state" / "runs").iterdir())
        assert remaining == ["c6-t1-001", "c6-t1-003", "c6-t1-004"], "remnants are kept for troubleshooting"


def test_resume_skips_finished_and_records_crash_as_uncertain_without_replay():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["okimg", "badimg"])
        (Path(d) / "work").mkdir()
        c.execute(limit=1)
        assert set(results(d)) == {"nolatest", "okimg"}
        # Simulate a crash after launch intent for badimg.
        c.ledger.write("intent", image="badimg", vm="c6-t1-002", digest="x", stage="launch")
        c2 = campaign(d, ["okimg", "badimg"])
        c2.execute()
        r = results(d)
        assert r["badimg"]["status"] == "uncertain_prior_attempt"
        events = [json.loads(x)["event"] for x in (Path(d) / "ledger.jsonl").read_text().splitlines()]
        assert events.count("launch") == 1, "crashed image must not be launched again"


def test_window_end_records_unstarted_images_instead_of_dropping_them():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["okimg", "badimg"])
        (Path(d) / "work").mkdir()
        c.execute(stop_after=time.time() - 1)
        r = results(d)
        assert r["okimg"]["status"] == r["badimg"]["status"] == "not_run_window_end"
        assert "launch" not in (json.loads(x)["event"] for x in (Path(d) / "ledger.jsonl").read_text().splitlines())


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)


def test_unverified_cleanup_without_a_libvirt_domain_is_retained_and_later_images_run():
    with tempfile.TemporaryDirectory() as d:
        c = campaign(d, ["stuckimg", "okimg"])
        (Path(d) / "work").mkdir()
        def gone(vm):
            # Nothing keeps running; only this run's files remain (the fake's shared busy flag is per-run here).
            (Path(d) / "state" / "stuck").unlink(missing_ok=True)
            return True
        c.domain_absent = gone
        c6_run.time.sleep, real = (lambda s: None), c6_run.time.sleep
        try:
            c.execute()
        finally:
            c6_run.time.sleep = real
        r = results(d)
        assert r["stuckimg"]["status"] == "orphan_preparation_retained" and r["okimg"]["status"] == "exited_0"
