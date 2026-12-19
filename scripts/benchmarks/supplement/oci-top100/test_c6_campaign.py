"""Offline tests for the C6 campaign driver (fake cloud, fake SSH). No provider or VM is touched."""

import json
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parent))
import c6_campaign as c6  # noqa: E402

CONSOLE = "boot...\n-----BEGIN SSH HOST KEY KEYS-----\nssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest root@vm\n-----END SSH HOST KEY KEYS-----\n"


class FakeCloud:
    transient = (ConnectionError,)

    def __init__(self, marker, absent=True):
        self.marker, self.log, self.absent_ok = marker, [], absent
        self.owned = {"fips": [], "servers": [], "volumes": [], "sgs": []}
        self.foreign = {"servers": ["foreign-server"], "volumes": ["foreign-volume"], "fips": [], "sgs": ["foreign-sg"]}
        self.deleted = []

    def security_group(self, name, source):
        assert source == "172.30.0.50/32" and name.startswith(self.marker)
        self.log.append("sg")
        self.owned["sgs"].append("sg-1")
        return "sg-1"

    def volume(self, name, size, image):
        self.log.append("vol-" + name.rsplit("-", 1)[1])
        self.owned["volumes"].append(name)
        return name

    def server(self, name, data, volumes, sg):
        assert "ssh_authorized_keys" in data and "ssh-ed25519" in data and len(volumes) == 2 and sg == "sg-1"
        self.log.append("server")
        self.owned["servers"].append("srv-1")
        return "srv-1"

    def floating_ip(self, marker, server):
        self.log.append("fip")
        self.owned["fips"].append("fip-1")
        return "fip-1", "172.30.101.99"

    def console(self, server):
        return CONSOLE

    def list_owned(self):
        return {k: list(v) for k, v in self.owned.items()}

    def delete(self, kind, ident):
        assert ident in self.owned[kind], "only marker-owned resources may be deleted"
        self.deleted.append((kind, ident))

    def absent(self, kind, ident):
        return self.absent_ok


class FakeRemote:
    plan = {}

    def __init__(self, address, key, known_hosts):
        assert Path(known_hosts).read_text().startswith(address + " ssh-ed25519 ")
        self.commands, self.puts, self.polls = [], [], 0

    def ssh(self, command, timeout=120):
        self.commands.append(command)
        if "cloud-init status" in command:
            return 0, "READY", ""
        if "c6_install.sh" in command:
            return (1, "boom", "") if self.plan.get("install") == "fail" else (0, "INSTALL_OK", "")
        if "tail -5 /srv/c6/run/stdout.log" in command:
            return 0, ("STOP: cleanup unverified for c6-r1-000" if self.plan.get("runner") == "stop" else ""), ""
        if "kill -0" in command:
            self.polls += 1
            return 0, "RUNNING" if self.polls < 2 else "DONE", ""
        return 0, "", ""

    def put(self, local, remote, timeout=600):
        self.puts.append(remote)

    def get(self, remote, local, timeout=600):
        name = Path(remote).name
        if name == "smoke.jsonl":
            status = "exited_nonzero" if self.plan.get("smoke") == "fail" else "exited_0"
            Path(local).write_text(json.dumps({"event": "image_result", "image": "hello-world", "status": status, "static": "deps_resolved"}) + "\n")
        elif name in ("ledger.jsonl", "stdout.log", "versions.txt", "install.log"):
            Path(local).write_text("x\n")
        else:
            return False
        return True


def campaign(d, cloud, end=None):
    tar = Path(d) / "src.tar"
    tar.write_bytes(b"tar")
    out = Path(d) / "campaign"
    out.mkdir()
    return c6.Campaign(cloud, FakeRemote, out, marker="c6-test", end=end or time.time() + 6 * 3600, source_tar=tar,
                       sleep=lambda s: None), out


def events(out):
    return [json.loads(x) for x in (out / "ledger.jsonl").read_text().splitlines()]


def test_full_flow_creates_in_order_runs_and_cleans_only_owned_resources():
    FakeRemote.plan = {}
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud("c6-test")
        camp, out = campaign(d, cloud)
        assert camp.run() == ("complete", "")
        assert cloud.log == ["sg", "vol-boot", "vol-data", "server", "fip"]
        assert [k for k, _ in cloud.deleted] == ["fips", "servers", "volumes", "volumes", "sgs"]
        assert not any("foreign" in i for _, i in cloud.deleted)
        ev = events(out)
        kinds = [e["event"] for e in ev]
        for needed in ("security-group", "server", "floating-ip", "ssh_ready", "staged", "install", "smoke", "runner_started",
                       "collected", "cleanup_done", "final"):
            assert needed in kinds, needed
        staged = next(e for e in ev if e["event"] == "staged")["sums"]
        assert staged["vmlinuz"] == c6.KERNEL_SHA and staged["kernel.config"] == c6.CONFIG_SHA
        remote_cmds = " ".join(camp.remote.commands)
        assert "setsid nohup" in remote_cmds and f"--stop-after {camp.end - c6.STOP_MARGIN_S}" in remote_cmds
        assert "--only hello-world" in remote_cmds and "sudo -E bash -c" in remote_cmds


def test_failed_smoke_never_starts_the_90_image_run_but_still_collects_and_cleans():
    FakeRemote.plan = {"smoke": "fail"}
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud("c6-test")
        camp, out = campaign(d, cloud)
        status, detail = camp.run()
        assert status == "stopped" and "smoke" in detail
        assert "setsid nohup" not in " ".join(camp.remote.commands)
        assert any(e["event"] == "collected" for e in events(out))
        assert [k for k, _ in cloud.deleted] == ["fips", "servers", "sgs"], "volumes are retained after a problem"
        assert next(e for e in events(out) if e["event"] == "volumes_retained")["volumes"] == ["c6-test-boot", "c6-test-data"]


def test_install_failure_stops_before_smoke_and_cleans():
    FakeRemote.plan = {"install": "fail"}
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud("c6-test")
        camp, out = campaign(d, cloud)
        assert camp.run()[0] == "stopped"
        assert "smoke" not in [e["event"] for e in events(out)] and len(cloud.deleted) == 3


def test_unverified_404_raises_after_attempting_every_delete():
    FakeRemote.plan = {}
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud("c6-test", absent=False)
        camp, _ = campaign(d, cloud)
        cloud.owned = {"fips": ["fip-1"], "servers": ["srv-1"], "volumes": ["v1", "v2"], "sgs": ["sg-1"]}
        try:
            camp.cleanup()
        except c6.Stop as error:
            assert "404" in str(error)
        else:
            raise AssertionError("cleanup passed without verified absence")
        assert len(cloud.deleted) == 5


def test_admission_window_hostkey_and_userdata():
    reserved = (("2026-12-17T16:00:00Z", "2026-12-17T17:00:00Z"),)
    start, end = "2026-12-17T16:00:00Z", "2026-12-18T09:00:00Z"
    assert c6.admit_window(c6.epoch(start) + 60, start, end, ()) == c6.epoch(end)
    for now, window, why in ((c6.epoch("2026-12-18T05:30:00Z"), (start, end), "four hours"), (c6.epoch(start) + 1, (start, end), "overlaps")):
        try:
            c6.admit_window(now, *window, reserved if why == "overlaps" else ())
        except c6.Stop as error:
            assert why in str(error)
        else:
            raise AssertionError("bad window admitted")
    assert c6.host_key(CONSOLE) == "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAItest"
    try:
        c6.host_key("no key here")
    except c6.Stop:
        pass
    else:
        raise AssertionError("missing host key accepted")
    data = json.loads(c6.user_data("ssh-ed25519 AAAA key").split("\n", 1)[1])
    assert data["ssh_pwauth"] is False and data["users"][0]["ssh_authorized_keys"] == ["ssh-ed25519 AAAA key"]


def test_early_invocation_and_replay_do_nothing():
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        with patch.object(c6, "ROOT", root), patch.object(time, "time", return_value=c6.epoch(c6.START) - 5):
            assert c6.scheduled(False) == 0 and not (root / "claim.json").exists()
        (root / "claim.json").write_text("{}")
        with patch.object(c6, "ROOT", root), patch.object(time, "time", return_value=c6.epoch(c6.START) + 5):
            assert c6.scheduled(False) == 0 and not (root / "state.json").exists()


def test_cleanup_retries_transient_outage_and_adopt_reuses_vm():
    FakeRemote.plan = {}
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud("c6-test")
        camp, out = campaign(d, cloud)
        assert camp.run()[0] == "complete"
        flaky = {"n": 0}
        real = cloud.list_owned

        def list_owned():
            flaky["n"] += 1
            if flaky["n"] < 3:
                raise ConnectionError("neutron timeout")
            return real()

        cloud.list_owned = list_owned
        cloud.owned = {"fips": ["fip-1"], "servers": ["srv-1"], "volumes": [], "sgs": []}
        camp.cleanup()
        assert sum(1 for e in events(out) if e["event"] == "cleanup_retry") == 2
        cloud2 = FakeCloud("c6-test")
        camp2 = c6.Campaign(cloud2, FakeRemote, out, marker="c6-test", end=time.time() + 6 * 3600, source_tar=Path(d) / "src.tar",
                            sleep=lambda s: None)
        assert camp2.run(adopt=True)[0] == "complete" and cloud2.log == []


def test_runner_self_stop_is_a_problem_and_keeps_volumes():
    FakeRemote.plan = {"runner": "stop"}
    with tempfile.TemporaryDirectory() as d:
        cloud = FakeCloud("c6-test")
        camp, out = campaign(d, cloud)
        status, detail = camp.run()
        assert status == "stopped" and "runner stopped itself" in detail
        assert [k for k, _ in cloud.deleted] == ["fips", "servers", "sgs"]
    FakeRemote.plan = {}


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
