"""State-machine proof without Nova, a deployment host, or a worker VM."""

import importlib.util
import json
from pathlib import Path

import pytest

PATH = Path(__file__).resolve().parents[1] / "deploy/kolla/operator/build_autoscale.py"
SPEC = importlib.util.spec_from_file_location("build_autoscale", PATH)
sc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sc)


class Clock:
    now = 10000

    def __call__(self):
        return self.now


class FakeCLI(sc.Operator):
    def __init__(self, config):
        super().__init__(config)
        self.observed = ("ACTIVE", "compute-a", "small")
        self.jobs = {"queued_small": 0, "queued_large": 1, "running": 0}
        self.members = {"compute-a", "compute-b"}
        self.events = []
        self.outcome = "VERIFY_RESIZE"
        self.destination = "compute-b"
        self.actual_destination = None
        self.available = True
        self.busy = False
        self.kolla = False
        self.fail_configure = False
        self.held = False
        self.checked = True
        self.verify = True

    def demand(self):
        return self.jobs

    def kolla_running(self):
        return self.kolla

    def cli(self, argv, timeout=45, output=False):
        command = tuple(argv[1:])
        if command[-2:] == ("-f", "json"):
            command = command[:-2]
        if argv[0] == "guest-fake":
            action, profile = command
            if action in ("drain", "rollback-stop") and self.busy:
                return {"busy": True}
            self.events.append(action)
            if action in ("drain", "rollback-stop"):
                self.held = True
                return {"running": False, "phase": "idle", "channel": "channel", "sequence": 7}
            if action in ("release", "cancel-drain"):
                self.held = False
                return {"held": False}
            memory, scratch, medium = sc.PROFILES[profile]
            return {
                "running": True,
                "held": self.held,
                "phase": "idle",
                "channel": "channel",
                "sequence": 8 if self.verify else 7,
                "memory_bytes": memory,
                "scratch_bytes": scratch,
                "storage": medium,
                "capacity": profile,
            }
        if argv[0] == "kolla-fake":
            self.events.append("reconfigure")
            if self.fail_configure:
                self.fail_configure = False
                raise sc.Deferred("reconfigure failed")
            return None
        if command[:2] == ("volume", "show"):
            return {"id": "root", "bootable": "true", "status": "in-use", "attachments": [{"server_id": "server"}]}
        if command[:2] == ("server", "show"):
            status, host, profile = self.observed
            return {"id": "server", "status": status, "OS-EXT-SRV-ATTR:host": host, "flavor": {"id": profile}}
        if command[:2] == ("flavor", "show"):
            profile = command[-1]
            return {
                "id": profile,
                "name": profile,
                "ram": (8192 if profile == "small" else 49152),
                "vcpus": 2,
                "properties": {"aggregate_instance_extra_specs:builder": "only"},
                "os-flavor-access:is_public": False,
            }
        if command[:2] == ("aggregate", "show"):
            return {
                "id": 17,
                "availability_zone": None if self.checked else "unexpected",
                "properties": "builder='only'",
                "hosts": sorted(self.members),
            }
        if command[:2] in (("aggregate", "add"), ("aggregate", "remove")):
            self.events.append(command[1])
            (self.members.add if command[1] == "add" else self.members.remove)(command[-1])
            return None
        if command[:3] == ("server", "resize", "--flavor"):
            self.events.append("resize")
            self.source = self.observed
            if self.outcome != "silent":
                self.observed = (self.outcome, self.actual_destination or self.destination, command[3])
            return None
        if command[:3] == ("server", "resize", "--revert"):
            self.events.append("revert")
            self.observed = self.source
        elif command[:3] == ("server", "resize", "--confirm"):
            self.events.append("confirm")
            self.observed = ("ACTIVE", *self.observed[1:])
        else:
            raise AssertionError(command)
        return None

    def choose_host(self, current, requirements):
        return self.destination if self.available else None


@pytest.fixture
def site(tmp_path):
    config = {
        "enabled": True,
        "server_id": "server",
        "boot_volume_id": "root",
        "aggregate_id": 17,
        "aggregate_key": "builder",
        "aggregate_value": "only",
        "openstack": ["osc-fake"],
        "guest_command": ["guest-fake"],
        "reconfigure_command": ["kolla-fake"],
        "flavors": {m: {"id": m, "name": m} for m in sc.PROFILES},
        "providers": {f"compute-{c}": c for c in "abc"},
        "retry_seconds": 12,
        **{k: str(tmp_path / k) for k in ("state_file", "globals_file", "failure_file", "lock_file")},
    }
    Path(config["globals_file"]).write_text("# first profile\n")
    cli, clock = FakeCLI(config), Clock()
    return config, cli, clock


def tick(site):
    config, cli, clock = site
    # A fresh process and newly read state at every persisted phase boundary.
    return sc.Scaler(config, cli, clock).run()


def finish(site):
    for _ in range(20):
        result = tick(site)
        if result == "resize state: complete":
            return
    pytest.fail(result)


def test_grow_then_shrink_after_quiet_window(site):
    config, cli, clock = site
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-b", "large")
    assert cli.events.count("resize") == cli.events.count("confirm") == 1
    assert not cli.held and cli.members == {"compute-a", "compute-b"}
    assert "40802189312" in Path(config["globals_file"]).read_text()
    assert tick(site) == "keep large"
    cli.jobs["queued_large"] = 0
    assert tick(site) == "keep large"
    clock.now += 1799
    assert tick(site) == "keep large"
    clock.now += 1
    finish(site)
    assert cli.observed[-1] == "small" and not cli.held
    assert "4294967296" in Path(config["globals_file"]).read_text()


@pytest.mark.parametrize("case", ["kolla", "running", "busy", "no-host", "dry-run", "idle", "bad-aggregate"])
def test_non_mutating_decisions(site, case):
    config, cli, clock = site
    if case == "kolla":
        cli.kolla = True
    elif case == "running":
        cli.jobs["running"] = 1
    elif case == "busy":
        cli.busy = True
    elif case == "no-host":
        cli.available = False
    elif case == "dry-run":
        config.pop("enabled")
    elif case == "idle":
        cli.jobs["queued_large"] = 0
    elif case == "bad-aggregate":
        cli.checked = False
        with pytest.raises(sc.Unsafe, match="availability zone"):
            tick(site)
        assert not cli.events
        return
    assert any(word in tick(site) for word in ("deferred", "keep", "dry-run"))
    assert not cli.events and Path(config["globals_file"]).read_text() == "# first profile\n"
    if case == "no-host":
        cli.available = True
        assert "backoff" in tick(site)
        clock.now += 12
        finish(site)
    elif case == "dry-run":
        assert not Path(config["state_file"]).exists()


@pytest.mark.parametrize("failure", ["wrong-host", "silent-active", "reconfigure", "no-sequence"])
def test_rollback(site, failure):
    config, cli, clock = site
    assert tick(site).endswith("steer")
    if failure == "silent-active":
        cli.outcome = "silent"
    elif failure == "wrong-host":
        cli.actual_destination = "compute-c"
    elif failure == "no-sequence":
        cli.verify = False
    else:
        cli.fail_configure = True
    assert tick(site).endswith("resize")
    if failure == "silent-active":
        clock.now += 601
    if failure == "no-sequence":
        for _ in range(3):
            tick(site)
        clock.now += 601
        assert tick(site).endswith("revert")
        cli.verify = True
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-a", "small")
    assert ("revert" in cli.events) == (failure != "silent-active")
    assert "confirm" not in cli.events and not cli.held
    assert Path(config["globals_file"]).read_text() == "# first profile\n"


def test_error_requires_operator(site):
    _, cli, _ = site
    cli.outcome = "ERROR"
    tick(site)
    tick(site)
    with pytest.raises(sc.Unsafe, match="ERROR"):
        tick(site)
    assert "confirm" not in cli.events and cli.events.count("resize") == 1


def test_placement_preference_and_reserved_ratio(site):
    config, _, _ = site
    op = sc.Operator({**config, "gpu_resource_classes": ["CUSTOM_GPU_*"]})
    resources = {}
    row = {"total": 8, "reserved": 2, "allocation_ratio": 2, "min_unit": 1, "max_unit": 8, "step_size": 1}
    for host in "abc":
        resources[host] = ({"VCPU": row}, {"VCPU": 8 if host == "a" else 6})
        resources[host + "-gpu"] = (
            {"CUSTOM_GPU_TEST": {**row, "total": 1, "reserved": 0, "allocation_ratio": 1}},
            {"CUSTOM_GPU_TEST": 1 if host == "c" else 0},
        )
    op.resources = resources.__getitem__
    op.cloud = lambda *cmd: [{"uuid": cmd[-1]}, {"uuid": cmd[-1] + "-gpu"}]
    assert op.choose_host("compute-a", {"VCPU": 4}) == "compute-a"
    assert op.choose_host("compute-a", {"VCPU": 5}) == "compute-c"
    resources["c-gpu"][1].clear()
    assert op.choose_host("compute-a", {"VCPU": 5}) is None
    op.c["allow_free_gpu_hosts"] = True
    assert op.choose_host("compute-a", {"VCPU": 5}) == "compute-b"


def test_state_is_durable_before_resize_call(site):
    config, cli, _ = site
    tick(site)
    real = cli.resize

    def interrupted(profile):
        assert json.loads(Path(config["state_file"]).read_text())["phase"] == "resize"
        real(profile)
        raise KeyboardInterrupt

    cli.resize = interrupted
    with pytest.raises(KeyboardInterrupt):
        tick(site)
    finish(site)
    assert cli.events.count("resize") == 1


@pytest.mark.parametrize(
    "operation,method",
    [
        ("drain", "guest"),
        ("steer", "set_members"),
        ("prepare", "guest"),
        ("configure", "reconfigure"),
        ("confirm", "settle"),
        ("release", "guest"),
    ],
)
def test_interruption_after_effect_can_resume(site, operation, method, monkeypatch):
    config, cli, _ = site
    real = getattr(cli, method)
    interrupted = False

    def effect(*args):
        nonlocal interrupted
        result = real(*args)
        phase = json.loads(Path(config["state_file"]).read_bytes())["phase"]
        if phase == operation and not interrupted and (phase != "release" or args[0] == "release"):
            interrupted = True
            raise KeyboardInterrupt
        return result

    monkeypatch.setattr(cli, method, effect)
    with pytest.raises(KeyboardInterrupt):
        finish(site)
    assert interrupted
    finish(site)
    assert not cli.held and cli.events.count("resize") == 1 and cli.events.count("confirm") == 1


def test_short_large_job_between_polls_delays_shrink(site):
    _, cli, clock = site
    finish(site)
    cli.jobs.update(queued_large=0, latest_finished_large_seconds=5)
    clock.now += 1800
    assert tick(site) == "keep large"
    assert cli.events.count("resize") == 1


def test_capacity_lost_after_drain_restarts_worker_and_backs_off(site):
    config, cli, clock = site
    assert tick(site).endswith("steer")
    cli.available = False
    assert "placement changed" in tick(site)
    assert "resize" not in cli.events and not cli.held
    assert cli.members == {"compute-a", "compute-b"}
    assert Path(config["globals_file"]).read_text() == "# first profile\n"
    assert "backoff" in tick(site)
    cli.available = True
    clock.now += 12
    finish(site)


def test_confirmation_requires_current_worker_receipt(site):
    _, cli, clock = site
    for _ in range(10):
        if tick(site).endswith("confirm"):
            break
    else:
        pytest.fail("confirm not reached")
    cli.verify = False
    assert tick(site).endswith("confirm")
    assert "confirm" not in cli.events and cli.held
    clock.now += 601
    assert tick(site).endswith("revert")
    cli.verify = True
    finish(site)
    assert cli.events.count("revert") == 1 and not cli.held


@pytest.mark.parametrize("operation", ["rollback-stop", "revert", "prepare", "reconfigure", "release"])
def test_interruption_during_rollback_can_resume(site, operation, monkeypatch):
    config, cli, _ = site
    cli.fail_configure = True
    run = cli.cli
    expected_phase = {
        "rollback-stop": "revert",
        "revert": "revert",
        "prepare": "restore",
        "reconfigure": "restore",
        "release": "restore-release",
    }[operation]
    interrupted = False

    def effect(argv, **kwargs):
        nonlocal interrupted
        receipt = run(argv, **kwargs)
        if cli.events[-1:] == [operation] and not interrupted:
            phase = json.loads(Path(config["state_file"]).read_bytes())["phase"]
            if phase == expected_phase:
                interrupted = True
                raise KeyboardInterrupt
        return receipt

    monkeypatch.setattr(cli, "cli", effect)
    with pytest.raises(KeyboardInterrupt):
        finish(site)
    assert interrupted
    finish(site)
    assert cli.events.count("resize") == cli.events.count("revert") == 1
    assert "confirm" not in cli.events and not cli.held
    assert Path(config["globals_file"]).read_text() == "# first profile\n"


def test_small_job_defers_shrink_without_resetting_large_quiet_window(site):
    _, cli, clock = site
    finish(site)
    cli.jobs.update(queued_large=0, running=1)
    clock.now += 1800
    assert tick(site) == "deferred: job running"
    cli.jobs["running"] = 0
    assert tick(site).endswith("steer")


def test_recent_large_completion_after_drain_cancels_shrink(site):
    _, cli, clock = site
    finish(site)
    cli.jobs["queued_large"] = 0
    clock.now += 1800
    assert tick(site).endswith("steer")
    cli.jobs["latest_finished_large_seconds"] = 1
    assert "demand changed" in tick(site)
    assert cli.events.count("resize") == 1 and not cli.held
