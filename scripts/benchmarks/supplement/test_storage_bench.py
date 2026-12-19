"""Offline tests for storage_bench (fake cloud + fake SSH): plan, NFS fallback, retention policy."""

import json
import sys
import tempfile
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import storage_bench as sb  # noqa: E402

CONSOLE = "-----BEGIN SSH HOST KEY KEYS-----\nssh-ed25519 AAAAC3Nz host\n-----END SSH HOST KEY KEYS-----\n"
FIO = json.dumps({"jobs": [{"read": {"io_bytes": 0, "bw": 0, "iops": 0},
                            "write": {"io_bytes": 10, "bw": 102400, "iops": 100, "clat_ns": {"percentile": {"50.000000": 1e6, "95.000000": 4e6, "99.000000": 5e6}}}}]})


class FakeCloud:
    def __init__(self, nfs_ok=True, fail_fio=False):
        self.nfs_ok, self.n = nfs_ok, 0
        self.owned = {"fips": [], "servers": [], "shares": [], "volumes": [], "sgs": []}
        self.deleted, self.ports = [], []

    def _id(self, kind, prefix):
        self.n += 1
        ident = f"{prefix}-{self.n}"
        self.owned[kind].append(ident)
        return ident

    def security_group(self, name, source):
        return self._id("sgs", "sg")

    def volume(self, name, size, image):
        return self._id("volumes", "vol")

    def server(self, name, data, volumes, sg):
        assert "ssh_authorized_keys" in data
        if name.endswith("-nfs"):
            assert "nfs-kernel-server" in data
        return self._id("servers", "srv")

    def floating_ip(self, marker, server):
        return self._id("fips", "fip"), f"172.30.9.{self.n}"

    def private_ip(self, server):
        return "192.168.0.50"

    def allow_port(self, sg, port, cidr):
        self.ports.append((port, cidr))

    def console(self, server):
        return CONSOLE

    def share(self, name, proto, size):
        sid = self._id("shares", "share")
        if proto == "NFS" and not self.nfs_ok:
            raise sb.ShareError(sid, "share status error")
        return sid, ("mon1:6789,mon2:6789:/volumes/x/y" if proto == "CEPHFS" else "172.30.0.11:/volumes/x/y"), 1.5

    def share_messages(self, sid):
        return ["Capabilities filter didn't succeed."]

    def allow(self, sid, kind, to):
        return "rule", "KEY==" if kind == "cephx" else None, 1.0

    def deny(self, sid, rule):
        return 1.0

    def delete_share(self, sid):
        self.owned["shares"].remove(sid)
        return 2.0

    def list_owned(self):
        return {k: list(v) for k, v in self.owned.items()}

    def delete(self, kind, ident):
        self.deleted.append((kind, ident))

    def absent(self, kind, ident):
        return True


class FakeRemote:
    fail_fio = False

    def __init__(self, address, key, known):
        assert Path(known).read_text().startswith(address)
        self.cmds = []

    def ssh(self, command, timeout=300):
        self.cmds.append(command)
        if "sudo fio " in command:
            return (1, "", "io error") if self.fail_fio else (0, FIO, "")
        if "python3 -c" in command:
            return 0, json.dumps({"create_ops": 1, "stat_ops": 2, "unlink_ops": 3}), ""
        return 0, "READY /usr/bin/fio /usr/sbin/exportfs", ""

    def must(self, command, timeout=300):
        code, out, err = self.ssh(command, timeout)
        if code:
            raise sb.Stop(err)
        return out


def bench(d, cloud):
    out = Path(d)
    return sb.Bench(cloud, FakeRemote, out, marker="sb-test", end=10**12, sleep=lambda s: None), out


def events(out):
    return [json.loads(x) for x in (out / "ledger.jsonl").read_text().splitlines()]


def test_plan_is_balanced_and_rotated():
    single, scale = sb.plan()
    assert len(single) == 9 and Counter(s["target"] for s in single) == Counter({t: 3 for t in sb.TARGETS})
    assert [s["target"] for s in single[:3]] != [s["target"] for s in single[3:6]]
    assert len(scale) == 18 and Counter((s["target"], s["clients"]) for s in scale) == Counter({(t, c): 2 for t in sb.TARGETS for c in sb.SCALE_COUNTS})


def test_full_run_with_manila_nfs_cleans_everything():
    FakeRemote.fail_fio = False
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud()
        b, out = bench(d, cloud)
        assert b.run() == ("complete", "")
        ev = events(out)
        kinds = Counter(e["event"] for e in ev)
        assert kinds["control"] == 2 * sb.CONTROL_SAMPLES and kinds["single"] == 9 * 4 and kinds["metadata"] == 9
        assert kinds["scale"] == 18 * len(sb.SCALE_PROFILES) and kinds["qd_sweep"] == 3 * len(sb.QD_SWEEP)
        assert {e["nfs_mode"] for e in ev if e["event"] == "mounted"} == {"manila"}
        deleted = Counter(k for k, _ in cloud.deleted)
        assert deleted["servers"] == 4 and deleted["volumes"] == 8 and deleted["shares"] == 2 and deleted["fips"] == 4


def test_manila_nfs_failure_falls_back_to_vm_and_keeps_the_errored_share():
    FakeRemote.fail_fio = False
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud(nfs_ok=False)
        b, out = bench(d, cloud)
        assert b.run()[0] == "complete"
        ev = events(out)
        failed = [e for e in ev if e["event"] == "manila_unavailable"]
        assert len(failed) == 1 and "Capabilities" in failed[0]["messages"][0]
        assert any(e["event"] == "nfs_server" for e in ev) and (2049, "192.168.0.0/24") in cloud.ports
        assert {e["nfs_mode"] for e in ev if e["event"] == "mounted"} == {"vm"}
        assert failed[0]["share"] not in [i for _, i in cloud.deleted], "errored share retained for troubleshooting"
        assert Counter(k for k, _ in cloud.deleted)["servers"] == 5


def test_problem_deletes_vms_but_keeps_volumes_and_shares():
    FakeRemote.fail_fio = True
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud()
        b, out = bench(d, cloud)
        status, _ = b.run()
        assert status == "stopped"
        kinds = {k for k, _ in cloud.deleted}
        assert "volumes" not in kinds and "shares" not in kinds and "servers" in kinds and "fips" in kinds
        retained = next(e for e in events(out) if e["event"] == "storage_retained")
        assert len(retained["volumes"]) == 8 and len(retained["shares"]) == 2
    FakeRemote.fail_fio = False


class DiagCloud(FakeCloud):
    """Client c3 never answers over SSH; console/info behavior is configurable."""

    def __init__(self, info_raises=False, big=False):
        super().__init__()
        self.info_raises, self.big = info_raises, big
        self.names = {}

    def server(self, name, data, volumes, sg):
        sid = super().server(name, data, volumes, sg)
        self.names[sid] = name
        return sid

    def console(self, server):
        return CONSOLE + ("x" * (sb.DIAG_MAX_BYTES * 2) if self.big else "boot log\n")

    def server_info(self, server):
        if self.info_raises:
            raise RuntimeError("info boom")
        return {"status": "ACTIVE", "fault": None, "host": "compute-7"}


class StuckRemote(FakeRemote):
    def ssh(self, command, timeout=300):
        if self.address == STUCK[0]:
            return 255, "", "refused"
        return super().ssh(command, timeout)


STUCK = [None]


def stuck_bench(d, cloud):
    ticks = iter(range(0, 10**7, 100))

    class R(StuckRemote):
        def __init__(self, address, key, known):
            super().__init__(address, key, known)
            self.address = address

    out = Path(d)
    clock = lambda: next(ticks)  # noqa: E731
    b = sb.Bench(cloud, R, out, marker="sb-test", end=10**12, clock=clock, sleep=lambda s: None)
    return b, out


def run_stuck(cloud, d):
    # fake floating ips are 172.30.9.<n>; the last client's address is the stuck one
    b, out = stuck_bench(d, cloud)
    orig = cloud.floating_ip

    def fip(marker, server):
        f, a = orig(marker, server)
        if cloud.names.get(server, "").endswith("-c3"):
            STUCK[0] = a
        return f, a

    cloud.floating_ip = fip
    return b, out


def check_stuck(b, out, cloud):
    status, detail = b.run()
    assert status == "stopped" and "c3 not ready over SSH" in detail
    ev = events(out)
    ready = [e for e in ev if e["event"] == "client_ready"]
    assert len(ready) == 3 and all("ready_after_s" in e for e in ready)
    diag = [e for e in ev if e["event"] == "server_diagnostics"]
    c3 = [e for e in diag if e["name"].endswith("-c3")]
    assert len(c3) == 1, "diagnosed exactly once (before cleanup), not duplicated"
    assert ev.index(c3[0]) < next(i for i, e in enumerate(ev) if e["event"] == "cleanup_begin")
    assert Counter(k for k, _ in cloud.deleted)["servers"] == 4, "cleanup unchanged"
    assert ev[-1]["event"] == "final"
    return c3[0]


def test_unready_client_console_is_saved_before_cleanup():
    with tempfile.TemporaryDirectory() as d:
        cloud = DiagCloud()
        b, out = run_stuck(cloud, d)
        e = check_stuck(b, out, cloud)
        path = Path(e["file"])
        assert path.parent == out and path.stat().st_mode & 0o777 == 0o600
        saved = json.loads(path.read_text())
        assert "boot log" in saved["console_tail"] and saved["info"]["host"] == "compute-7"
        assert e["status"] == "ACTIVE" and e["host"] == "compute-7"


def test_diagnostics_are_size_bounded():
    with tempfile.TemporaryDirectory() as d:
        cloud = DiagCloud(big=True)
        b, out = run_stuck(cloud, d)
        e = check_stuck(b, out, cloud)
        assert e["console_bytes"] == sb.DIAG_MAX_BYTES
        assert json.loads(Path(e["file"]).read_text())["console_truncated"] is True


def test_diagnostic_failures_never_block_cleanup():
    with tempfile.TemporaryDirectory() as d:
        cloud = DiagCloud(info_raises=True)
        b, out = run_stuck(cloud, d)
        orig = cloud.console
        seen = []

        def console(server):
            if server in seen:  # first call per server is the host-key wait
                raise RuntimeError("console boom")
            seen.append(server)
            return orig(server)

        cloud.console = console
        e = check_stuck(b, out, cloud)
        assert "console boom" in e["console_error"]
        assert "info boom" in json.loads(Path(e["file"]).read_text())["info_error"]


def test_diagnostics_write_error_is_swallowed():
    with tempfile.TemporaryDirectory() as d:
        cloud = DiagCloud()
        b, out = run_stuck(cloud, d)
        b.out = out / "missing" / "dir"  # file write fails; ledger lives on its own path
        b.ledger = sb.Ledger(out / "ledger.jsonl", "sb-test")
        b.diagnose("srv-x", "test")
        assert [e["event"] for e in events(out)] == ["server_diagnostics_failed"]


def test_fio_summary_picks_dominant_direction():
    row = sb.fio_summary("noise\n" + FIO)
    assert row["bw_mib_s"] == 100 and row["clat_p95_ms"] == 4 and row["clat_p99_ms"] == 5


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
