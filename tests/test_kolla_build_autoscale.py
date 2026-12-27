"""State-machine proof without Nova, a deployment host, or a worker VM."""

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
PATH = ROOT / "deploy/kolla/operator/build_autoscale.py"
SPEC = importlib.util.spec_from_file_location("build_autoscale", PATH)
sc = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sc)

RAM = {"small": 8192, "large": 65536}
HOST_MIB = 98304


def request(number):
    return f"req-00000000-0000-4000-8000-{number:012d}"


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
        self.actual_destination = None
        self.available = True
        # The usual case: the current host cannot take the large flavor, so the worker has to move.
        self.others = {"a": 40960, "b": 24576, "c": 24576}
        # This server's Placement allocations; Nova holds two from the resize until confirm or revert.
        self.allocations = [("a", "small")]
        self.busy = False
        self.kolla = self.orphan = False
        self.fail_configure = False
        self.held = None
        self.checked = True
        self.verify = True
        self.asked, self.old_replicas = [], set()
        self.nova = {3: "confirmed", 5: "reverted"}  # Migration status by id; everything else is in `rows`.
        self.rows = {number: self.row("compute-a", "compute-b") for number in self.nova}
        self.nova_actions = {request(3): ["resize", None], request(5): ["resize", None], request(4): ["reboot", None]}
        self.ours = set()  # The migrations that the scaler's own requests created.
        self.answers = True  # Whether the client gets Nova's answer to a resize request.
        self.refuse = None  # An HTTP status with which Nova refuses it.
        self.late = None  # A request that is still under way to Nova.
        self.running, self.absent, self.sequence = True, False, 7

    @staticmethod
    def row(source, dest, kind="resize", flavors=(1, 2)):
        return {"Source Compute": source, "Dest Compute": dest, "Type": kind, "Old Flavor": flavors[0]} | {
            "New Flavor": flavors[1]
        }

    def act(self, kind, host=None, profile=None, status="finished", error=None, ours=False):
        """Nova accepts an operation; `host` is where the server ends up."""
        number = max([*self.nova, 5]) + 1
        self.nova_actions[request(number)] = [kind, error]
        if status:
            self.nova[number] = status
            self.rows[number] = self.row(self.observed[1], host, kind={"migrate": "migration"}.get(kind, kind))
            self.ours |= {number} if ours else set()
        return number

    def foreign(self, status="VERIFY_RESIZE", host="compute-b", profile="large", **row):
        """Another administrator resizes the server."""
        self.source = self.observed
        self.act("resize", host, status="finished" if status == "VERIFY_RESIZE" else "confirmed", **row)
        self.observed = (status, host, profile)

    def in_progress(self):
        return self.observed[0] != "ACTIVE" or self.late is not None

    def submitted(self, profile):
        """Nova executes the scaler's request."""
        self.late = None
        assert self.observed == ("ACTIVE", self.observed[1], "small" if profile == "large" else "large")
        self.source = self.observed
        if self.outcome == "silent":
            return self.act("resize", status=None, ours=True)
        # Nova picks inside the steered aggregate and claims the full flavor beside the old allocation.
        (steered,) = self.members
        host = self.actual_destination or steered
        provider = host[-1]
        assert HOST_MIB - self.used(provider) >= RAM[profile], "NoValidHost"
        self.allocations.append((provider, profile))
        number = self.act("resize", host, status="error" if self.outcome == "ERROR" else "finished", ours=True)
        self.observed = (self.outcome, host, profile)
        return number

    def resize_request(self, profile, log):
        self.events.append("resize")
        assert self.held and not self.running, "resized a worker that is not fenced"
        post = 'REQ: curl -g -i -X POST https://nova.test/v2.1/servers/server/action -H "X: y" -d \'{"resize": {}}\'\n'
        text = "REQ: curl -g -i -X GET https://nova.test/v2.1/servers/server\nRESP: [200] x\n" + post
        if self.refuse:
            text += f"RESP: [{self.refuse}] x-openstack-request-id: {request(99)}\n"
        elif self.answers == "late":
            self.late = profile
        else:
            number = self.submitted(profile)
            if self.answers:
                text += f"RESP: [202] x-openstack-request-id: {request(number)}\n"
        if self.answers != "no-log":
            log.write(text.encode())
        if self.refuse or self.answers is not True:
            raise sc.Deferred("osc failed")

    def demand(self):
        return {"latest_finished_large_seconds": None} | self.jobs

    def guest_answer(self, action, profile, scratch, tmpfs, image, transition):
        """The contract of build_autoscale_guest.py, which has its own tests below."""
        expected = self.profiles[profile]
        assert (scratch, tmpfs, image) == tuple(
            map(str, (expected.scratch_bytes, expected.tmpfs_gib, expected.image_gib))
        )
        if action == "role-status":
            return {}
        if action == "health":
            return {"held": self.held is not None, "running": self.running and not self.absent}
        self.events.append(action)
        journal = {"phase": "idle", "channel": "channel", "sequence": self.sequence}
        if action == "drain":
            assert self.held in (None, transition)
            self.held = transition  # Durable even while the worker is still busy.
            if self.busy:
                self.events.pop()
                return {"busy": "the worker is finishing a job"}
        if action == "held":
            self.events.pop()
            return {"held": self.held == transition}
        if action in ("cancel", "release"):
            assert not (self.held and self.in_progress()), "unheld while Nova is not settled"
        if action in ("cancel", "release", "status") and not self.held:
            if action != "status":
                return {"held": False}
        elif self.held != transition:
            return {"refused": "the worker hold does not belong to this transition"}
        if action in ("drain", "stop"):
            self.running = False
        if action == "cancel":
            if self.absent:
                return {"held": True, "absent": True}
            self.running, self.held = True, None
            return {"held": False}
        if action == "release":
            assert self.running and self.verify
            self.held = None
            return {"held": False}
        if action != "status":
            return {**journal, "held": True, "running": self.running, "absent": self.absent}
        self.sequence += self.verify
        return {
            **journal,
            "running": self.running,
            "held": self.held is not None,
            "ready": self.running and self.verify,
            "sequence": self.sequence,
            "memory_bytes": expected.memory_gib * sc.GIB,
            "scratch_bytes": expected.scratch_bytes,
            "storage": {"small": "disk", "large": "ram"}[profile],
            "capacity": profile,
        }

    def kolla_running(self):
        return self.kolla

    def submitting(self):
        return self.orphan

    def used(self, provider):
        own = sum(RAM[profile] for host, profile in self.allocations if host == provider)
        return self.others[provider] + own if self.available else HOST_MIB

    def fetch(self, origin, path, schemes, headers=None):
        assert path == "/v1/ready" and not headers, "the worker key must not go to a plain HTTP replica"
        self.asked.append(origin)
        return {"status": "ready"} | ({"build_capacity_scheduling": True} if origin not in self.old_replicas else {})

    def cli(self, argv, timeout=45, output=False, env=None, log=None):
        command = tuple(argv[1:])
        if command[-2:] == ("-f", "json"):
            command = command[:-2]
        if argv[0] == "guest-fake":
            return self.guest_answer(*command)
        if argv[0] == "kolla-fake":
            self.events.append("reconfigure")
            transition = env["PALIMPSEST_BUILD_AUTOSCALE_TRANSITION"]
            assert transition and transition == self.held, "the role would refuse"
            if self.fail_configure:
                self.fail_configure = False
                raise sc.Deferred("reconfigure failed")
            self.running, self.absent, self.sequence = True, False, self.sequence + self.verify
            return None
        if "migration" in command:
            assert command == (
                *("--os-compute-api-version", "2.59", "server", "migration", "list", "--server", "server"),
            )
            return [
                {"Id": number, "UUID": f"migration-{number}", "Status": status, **self.rows[number]}
                for number, status in self.nova.items()
            ]
        if "event" in command:
            assert command[2:] == ("server", "event", "list", "--long", "server")
            return [
                {"Request ID": key, "Action": kind, "Message": error, "Start Time": key[-12:]}
                for key, (kind, error) in self.nova_actions.items()
            ]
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
                "ram": RAM[profile],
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
        if command[:3] == ("resource", "provider", "inventory"):
            row = {"reserved": 0, "allocation_ratio": 1.0, "min_unit": 1, "step_size": 1}
            return [
                {**row, "resource_class": "MEMORY_MB", "total": HOST_MIB, "max_unit": HOST_MIB},
                {**row, "resource_class": "VCPU", "total": 64, "max_unit": 64},
            ]
        if command[:3] == ("resource", "provider", "usage"):
            return [{"resource_class": "MEMORY_MB", "usage": self.used(command[-1])}]
        if command[:3] == ("resource", "provider", "list"):
            return [{"uuid": command[-1]}]
        if "--flavor" in command:
            assert command == ("--debug", "server", "resize", "--flavor", command[4], "server")
            return self.resize_request(command[4], log)
        if command[:3] in (("server", "resize", "--revert"), ("server", "resize", "--confirm")):
            action = command[2].strip("-")
            self.events.append(action)
            assert self.observed[0] == "VERIFY_RESIZE" and max(self.nova) in self.ours, f"{action} of a foreign resize"
            assert self.held, f"{action} without the hold"
            self.nova_actions[request(max(self.nova) + 1000)] = [f"{action}Resize", None]
            self.nova[max(self.nova)] = f"{action}ed"
            if action == "revert":
                self.observed, self.running = self.source, False
                self.allocations.pop()
            else:
                self.observed = ("ACTIVE", *self.observed[1:])
                self.allocations.pop(0)
        else:
            raise AssertionError(command)
        return None


@pytest.fixture
def site(tmp_path):
    return make_site(tmp_path)


def make_site(tmp_path):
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
        "flavors": {m: {"id": m, "name": m} for m in RAM},
        "providers": {f"compute-{c}": c for c in "abc"},
        "gpu_resource_classes": ["CUSTOM_GPU_*"],
        "retry_seconds": 12,
        "hub_replicas": ["http://hub-a.test:8020", "http://hub-b.test:8020"],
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


def fenced_with_an_alert(site, rounds=4):
    """Time alone changes nothing: held, not running, the failure file written, no settlement in Nova."""
    config, cli, clock = site
    before = [event for event in cli.events if event in ("confirm", "revert", "reconfigure", "prepare", "release")]
    for _ in range(rounds):
        note = tick(site)
        assert note.startswith(sc.ATTENTION) and "--resolve" in note
        clock.now += 5000
    assert cli.held and Path(config["failure_file"]).exists()
    after = [event for event in cli.events if event in ("confirm", "revert", "reconfigure", "prepare", "release")]
    assert after == before


def resolve(site, transition=None):
    config, cli, clock = site
    state = json.loads(Path(config["state_file"]).read_bytes())
    if "submitted_at" in state:
        clock.now = max(clock.now, state.get("submission_ended_at", state["submitted_at"]) + 300)
    return sc.Scaler(config, cli, clock).resolve(transition or state["id"])


def settled_by_the_operator(site, mode=None):
    """The documented way out: settle the server in Nova, then tell the scaler."""
    config, cli, _ = site
    if cli.observed[0] != "ACTIVE":
        with pytest.raises(sc.Unsafe, match="first confirm, revert or repair"):
            resolve(site)
        cli.observed = ("ACTIVE", *cli.observed[1:])
        cli.nova[max(cli.nova)] = "confirmed"
    assert resolve(site).startswith("resolved")
    finish(site)
    assert cli.running and not cli.held
    text = Path(config["globals_file"]).read_text()
    assert ('capacity: "large"' in text) == (cli.observed[-1] == "large"), "the worker got the other profile"


def test_grow_then_shrink_after_quiet_window(site):
    config, cli, clock = site
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-b", "large")
    assert cli.events.count("resize") == cli.events.count("confirm") == 1
    assert not cli.held and cli.members == {"compute-a", "compute-b"}
    assert yaml.safe_load(Path(config["globals_file"]).read_text()) == {
        "palimpsest_build_worker_managed_storage": "ram",
        "palimpsest_build_worker_capacity": "large",
        "palimpsest_build_worker_memory": "62g",
        "palimpsest_image_scratch_bytes": 53687091200,
        "palimpsest_build_worker_guest_ram_mib": 65536,
        "palimpsest_build_worker_ram_tmpfs_gib": 57,
        "palimpsest_build_worker_ram_image_gib": 56,
    }
    assert tick(site) == "keep large"
    cli.jobs["queued_large"] = 0
    assert tick(site) == "keep large"
    clock.now += 1799
    assert tick(site) == "keep large"
    clock.now += 1
    finish(site)
    assert cli.observed[-1] == "small" and not cli.held
    assert "4294967296" in Path(config["globals_file"]).read_text()


@pytest.mark.parametrize("case", ["kolla", "no-host", "dry-run", "idle", "bad-aggregate"])
def test_non_mutating_decisions(site, case):
    config, cli, clock = site
    if case == "kolla":
        cli.kolla = True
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
        assert "no outcome yet" in tick(site) and phase(site) == "resize", "time is no evidence"
        cli.nova_actions[request(6)][1] = "Error"  # Only now Nova says so.
    if failure == "no-sequence":
        for _ in range(3):
            tick(site)
        clock.now += 601
        assert "not ready" in tick(site)
        assert json.loads(Path(config["state_file"]).read_bytes())["phase"] == "revert"
        cli.verify = True
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-a", "small")
    assert ("revert" in cli.events) == (failure != "silent-active")
    assert "confirm" not in cli.events and not cli.held
    assert Path(config["globals_file"]).read_text() == "# first profile\n"


def test_error_is_reported_and_followed_until_nova_recovers(site):
    config, cli, clock = site
    cli.outcome = "ERROR"
    tick(site)
    tick(site)
    assert "ERROR" in tick(site) and "ERROR" in Path(config["failure_file"]).read_text()
    assert "confirm" not in cli.events and cli.events.count("resize") == 1 and cli.held
    cli.observed = cli.source  # An operator resets and restores the server.
    finish(site)
    assert cli.running and not cli.held and cli.events.count("resize") == 1
    assert "latched" in tick(site)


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
    # compute-a fits but has a free GPU, so moving to the GPU-free host wins.
    assert op.choose_host("compute-a", {"VCPU": 4}) == ("compute-c", "compute-b: has a free GPU")
    assert op.choose_host("compute-a", {"VCPU": 5}) == (
        "compute-c",
        "compute-a: VCPU free 4 < 5; compute-b: has a free GPU",
    )
    resources["c-gpu"][1].clear()
    assert op.choose_host("compute-a", {"VCPU": 4})[0] == "compute-a"
    assert op.choose_host("compute-a", {"VCPU": 5})[0] is None
    op.c["allow_free_gpu_hosts"] = True
    assert op.choose_host("compute-a", {"VCPU": 5})[0] == "compute-b"
    host, skipped = op.choose_host("compute-a", {"VCPU": 5, "MEMORY_MB": 1})
    assert host is None and "compute-a: VCPU free 4 < 5, no MEMORY_MB inventory" in skipped
    assert "outside the allowed units" in op.choose_host("compute-a", {"VCPU": 0})[1]


def test_worker_moves_when_only_another_host_fits(site):
    _, cli, _ = site
    # 49152 MiB free here: enough for the former 48 GiB flavor, not for 64 GiB.
    assert HOST_MIB - cli.used("a") == 49152
    cli.others["b"] = HOST_MIB - RAM["large"] + 1
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-c", "large")
    assert cli.allocations == [("c", "large")] and not cli.held
    assert cli.members == {"compute-a", "compute-b"}


def test_no_fitting_host_only_logs_and_keeps_the_queue(site):
    config, cli, clock = site
    cli.others = {"a": 40960, "b": HOST_MIB - 65535, "c": HOST_MIB}
    for _ in range(5):  # More rounds than max_failures: waiting for room must not latch the scaler.
        assert tick(site) == (
            "deferred: no host fits the large flavor (compute-a: MEMORY_MB free 49152 < 65536; "
            "compute-b: MEMORY_MB free 65535 < 65536; compute-c: MEMORY_MB free 0 < 65536); "
            "worker left running, jobs stay queued"
        )
        assert "backoff" in tick(site)
        clock.now += 12
    assert not cli.events and not cli.held and cli.jobs["queued_large"] == 1
    assert cli.observed == ("ACTIVE", "compute-a", "small")
    assert cli.members == {"compute-a", "compute-b"}
    assert Path(config["globals_file"]).read_text() == "# first profile\n"
    assert not Path(config["failure_file"]).exists()
    cli.others["c"] = 0
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-c", "large")


@pytest.mark.parametrize("missing", [0, 1])
def test_same_host_needs_the_large_flavor_beside_the_current_allocation(site, missing):
    _, cli, _ = site
    cli.others = {"a": HOST_MIB - RAM["small"] - RAM["large"] + missing, "b": HOST_MIB, "c": HOST_MIB}
    if missing:
        # Crediting the server's own 8192 MiB would claim a fit that Nova refuses after the worker stopped.
        assert HOST_MIB - cli.others["a"] > RAM["large"]
        assert "compute-a: MEMORY_MB free 65535 < 65536" in tick(site)
        assert not cli.events and not cli.held
    else:
        finish(site)
        assert cli.observed == ("ACTIVE", "compute-a", "large")
        assert cli.allocations == [("a", "large")]


BAD_LARGE = {
    "scratch-over-image": ({"scratch_bytes": 57 * sc.GIB}, "scratch_bytes does not fit in the RAM image"),
    "scratch-fills-image": ({"scratch_bytes": 56 * sc.GIB}, "scratch_bytes does not fit in the RAM image"),
    "image-over-ram": ({"image_gib": 70, "tmpfs_gib": 71}, "do not fit in the guest RAM"),
    "image-over-tmpfs": ({"tmpfs_gib": 56}, "image_gib must be smaller"),
    "old-flavor": ({"ram_mib": 49152}, "do not fit in the guest RAM"),
    "scratch-over-memory": ({"memory_gib": 50}, "container memory limit"),
    "memory-over-ram": ({"memory_gib": 64}, "memory_gib does not fit"),
    "memory-over-role": ({"ram_mib": 131072, "memory_gib": 100}, "99g limit"),
}


@pytest.mark.parametrize("sizes,message", BAD_LARGE.values(), ids=BAD_LARGE)
def test_inconsistent_sizes_are_rejected_before_any_effect(site, sizes, message, monkeypatch, tmp_path):
    config, _, _ = site
    config["flavors"]["large"].update(sizes)
    source = tmp_path / "config.json"
    source.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source)])
    monkeypatch.setattr(sc.subprocess, "run", lambda *a, **k: pytest.fail("contacted an external system"))
    with pytest.raises(SystemExit, match=message):
        sc.main()
    assert not any(Path(config[k]).exists() for k in ("lock_file", "state_file", "failure_file"))


@pytest.mark.parametrize(
    "mode,sizes",
    [
        ("large", {"scratch": 1}),
        ("large", {"memory_gib": "62g"}),
        ("large", {"image_gib": True}),
        ("large", {"tmpfs_gib": 0}),
        ("small", {"image_gib": 4}),
    ],
)
def test_malformed_sizes_are_rejected(mode, sizes):
    with pytest.raises(sc.Unsafe, match=f"{mode}: unknown or non-positive"):
        sc.profiles({"small": {}, "large": {}, mode: sizes})


def test_operator_sizes_reach_every_consumer(site, monkeypatch, capsys, tmp_path):
    config, _, clock = site
    config["flavors"]["large"].update(
        ram_mib=90112, memory_gib=86, scratch_bytes=60 * sc.GIB, tmpfs_gib=80, image_gib=79
    )
    source = tmp_path / "config.json"
    source.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source), "--print-globals", "large"])
    sc.main()
    text = capsys.readouterr().out
    assert "Worker mode file: ram 80 79\n" in text
    assert yaml.safe_load(text)["palimpsest_build_worker_memory"] == "86g"
    cli = FakeCLI(config)  # Its guest fake checks the sizes sent with every action.
    with pytest.raises(sc.Unsafe, match="ram_mib"):
        cli.flavor("large")  # Nova still reports 65536 MiB.
    monkeypatch.setitem(RAM, "large", 90112)
    cli.others["b"] = 0
    finish((config, cli, clock))
    assert cli.observed == ("ACTIVE", "compute-b", "large")
    assert Path(config["globals_file"]).read_text() == text


def test_installation_example_shows_the_default_sizes():
    text = (ROOT / "docs/install.md").read_text()
    (example,) = (b for b in re.findall(r"```json\n(.*?)```", text, re.S) if '"shrink_after_seconds"' in b)
    flavors = json.loads(example)["flavors"]
    assert sc.profiles(flavors) == sc.profiles({"small": {}, "large": {}}) == sc.DEFAULTS
    assert flavors["large"].keys() == {"id", "name", *sc.Profile._fields}


def ram_helper(tmp_path, memory_gib, **env):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    for name, body in {
        "mountpoint": "exit 1",
        "awk": f"echo {memory_gib}",
        "mount": 'echo "mount $*"',
        "truncate": 'echo "truncate $*"',
        "mkfs.ext4": "exit 0",
    }.items():
        (stubs / name).write_text(f"#!/bin/sh\n{body}\n")
        (stubs / name).chmod(0o755)
    settings = {"RAM": tmp_path / "ram", "WORK": tmp_path / "work", "JOURNAL": tmp_path / "saved", **env}
    return subprocess.run(
        ["bash", str(PATH.with_name("palimpsest-build-ram")), "up"],
        env={
            "PATH": f"{stubs}:{os.environ['PATH']}",
            **{f"PALIMPSEST_BUILD_{key}": str(value) for key, value in settings.items()},
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    "line,memory_gib,expected",
    [
        (None, 62, sc.DEFAULTS["large"][-2:]),  # An unmanaged worker keeps the script's own, equal defaults.
        ("ram 57 56\n", 62, (57, 56)),
        ("ram 80 79\n", 86, (80, 79)),
        ("ram 57 56\n", 47, "not enough RAM"),
        ("ram\n", 62, "mode file must be"),
        ("ram 57 56 1\n", 62, "mode file must be"),
    ],
)
def test_ram_helper_uses_the_sizes_in_the_mode_file(tmp_path, line, memory_gib, expected):
    env = {}
    if line is not None:
        mode = tmp_path / "mode"
        mode.write_text(line)
        # Leftover sizes in /etc/default must not compete with the scaler's values.
        env = {"MODE_FILE": mode, "TMPFS_GIB": 42, "IMAGE_GIB": 41}
    result = ram_helper(tmp_path, memory_gib, **env)
    if isinstance(expected, str):
        assert result.returncode and expected in result.stderr and not result.stdout
        return
    assert not result.returncode, result.stderr
    tmpfs, image = expected
    assert f"size={tmpfs}g," in result.stdout and f"truncate -s {image}G" in result.stdout


def test_state_is_durable_before_resize_call(site):
    config, cli, clock = site
    tick(site)
    real = cli.resize

    def interrupted(profile):
        assert json.loads(Path(config["state_file"]).read_text())["phase"] == "resize"
        real(profile)
        raise KeyboardInterrupt

    cli.resize = interrupted
    with pytest.raises(KeyboardInterrupt):
        tick(site)
    # A resize exists, but nothing proves whose it is.
    fenced_with_an_alert(site)
    assert cli.events.count("resize") == 1 and "revert" not in cli.events
    settled_by_the_operator(site)


@pytest.mark.parametrize(
    "operation,method",
    [
        ("drain", "guest"),
        ("steer", "set_members"),
        ("prepare", "guest"),
        ("configure", "reconfigure"),
        ("confirm", "settle"),
        ("unhold", "guest"),
    ],
)
def test_interruption_after_effect_can_resume(site, operation, method, monkeypatch):
    _, cli, _ = site
    real = getattr(cli, method)
    interrupted = False

    def effect(*args):
        nonlocal interrupted
        result = real(*args)
        current = phase(site)
        if current == operation and not interrupted and (current != "unhold" or args[0] == "release"):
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
    assert tick(site) == "deferred in confirm: the worker is not ready"
    assert "confirm" not in cli.events and cli.held
    clock.now += 601
    assert "not confirmed in time" in tick(site)
    cli.verify = True
    finish(site)
    assert cli.events.count("revert") == 1 and not cli.held


@pytest.mark.parametrize("operation", ["stop", "revert", "prepare", "reconfigure", "release"])
def test_interruption_during_rollback_can_resume(site, operation, monkeypatch):
    config, cli, _ = site
    cli.fail_configure = True
    run = cli.cli
    expected_phase = {
        "stop": "revert",
        "revert": "revert",
        "prepare": "restore",
        "reconfigure": "restore",
        "release": "unhold",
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


def phase(site):
    state = Path(site[0]["state_file"])
    return json.loads(state.read_bytes()).get("phase") if state.exists() else None


def reach(site, wanted):
    for _ in range(12):
        if phase(site) == wanted:
            return
        tick(site)
    pytest.fail(f"{wanted} not reached")


def lose_receipt(cli, monkeypatch, method, action):
    """The next such call takes effect, but its answer never arrives."""
    real, lost = getattr(cli, method), []

    def effect(*args):
        result = real(*args)
        if args[0] == action and not lost:
            lost.append(True)
            raise sc.Deferred("receipt lost")
        return result

    monkeypatch.setattr(cli, method, effect)
    return lost


def test_lost_cancellation_receipt_can_only_finish_the_cancellation(site, monkeypatch):
    _, cli, clock = site
    reach(site, "steer")
    cli.jobs["queued_large"] = 0
    lost = lose_receipt(cli, monkeypatch, "guest", "cancel")
    assert "receipt lost" in tick(site) and lost and phase(site) == "cancel"
    assert cli.held is None and cli.running
    cli.jobs["queued_large"] = 1
    assert tick(site) == "resize state: complete"
    assert "resize" not in cli.events and "backoff" in tick(site)
    clock.now += 12
    finish(site)
    assert cli.observed[-1] == "large"


@pytest.mark.parametrize("change", ["unheld", "other-hold", "running", "cursor"])
def test_resize_needs_the_fence_of_this_transition_at_the_last_moment(site, change):
    config, cli, _ = site
    reach(site, "steer")
    if change == "unheld":
        cli.held = None
    elif change == "other-hold":
        cli.held = "somebody else"
    elif change == "running":
        cli.running = True
    else:
        cli.sequence += 1
    for _ in range(3):
        assert phase(site) == "steer"
        tick(site)
    assert "resize" not in cli.events and phase(site) in ("cancel", None)


def test_readiness_must_be_answered_before_confirm_and_before_release(site):
    _, cli, _ = site
    reach(site, "confirm")
    cli.verify = False
    for _ in range(2):
        assert "not ready" in tick(site)
    assert "confirm" not in cli.events
    cli.verify = True
    reach(site, "release")
    cli.verify = False
    assert "not ready" in tick(site) and cli.held
    cli.verify = True
    finish(site)


@pytest.mark.parametrize("broken", ["demand", "guest"])
@pytest.mark.parametrize("start", ["drain", "steer"])
def test_bounded_failures_before_the_resize_return_the_source_to_service(site, monkeypatch, broken, start):
    config, cli, clock = site
    if start == "drain":
        cli.busy = True
        tick(site)
        cli.busy = False
    else:
        reach(site, "steer")
    assert phase(site) == start and cli.held

    def down(*args):
        if args[:1] not in (("held",), ("cancel",), ("health",)):
            raise sc.Deferred("unreachable")
        return real(*args)

    real = getattr(cli, broken)
    monkeypatch.setattr(cli, broken, down)
    results = [tick(site) for _ in range(3)]
    assert phase(site) == "cancel", results
    assert tick(site) == "resize state: complete"
    assert cli.running and not cli.held and "resize" not in cli.events
    assert cli.members == {"compute-a", "compute-b"}


def test_repeated_failures_latch_with_the_worker_serving(site, monkeypatch):
    config, cli, clock = site
    cli.refuse = 409
    for _ in range(3):
        reach(site, "resize")
        clock.now += 601
        finish(site)
        clock.now += 13
    assert json.loads(Path(config["failure_file"]).read_text()) == {"reason": "repeated resize failures"}
    assert "latched" in tick(site) and cli.running and not cli.held
    assert cli.observed == ("ACTIVE", "compute-a", "small")


@pytest.mark.parametrize("stop", ["disabled", "failure-file"])
@pytest.mark.parametrize("at", ["drain", "steer", "resize", "configure", "confirm", "release", "revert", "restored"])
def test_switching_off_never_abandons_a_transition(site, stop, at):
    config, cli, clock = site
    if at in ("revert", "restored"):
        cli.fail_configure = True
    if at == "drain":
        cli.busy = True
        tick(site)
        cli.busy = False
    reach(site, at)
    if stop == "disabled":
        config["enabled"] = False
    else:
        Path(config["failure_file"]).write_text("{}")
        if at in ("drain", "steer"):
            before = list(cli.events)
            assert "latched before submission" in tick(site)
            assert phase(site) == at and cli.held and cli.events == before
            # A latch cannot by itself cancel; the phase can still expire and drive recovery.
            clock.now = json.loads(Path(config["state_file"]).read_bytes())["deadline"]
    for _ in range(12):
        tick(site)
        if not phase(site):
            break
    assert not phase(site) and cli.running and not cli.held
    before = list(cli.events)
    clock.now += 5000
    cli.jobs["queued_large"] = 1 if cli.observed[-1] == "small" else 0
    for _ in range(3):
        tick(site)
    assert cli.events == before, "a new transition started while switched off"
    if at in ("drain", "steer"):
        assert "resize" not in cli.events


@pytest.mark.parametrize("found_in", ["confirm", "revert", "restore"])
def test_late_confirmation_goes_forward(site, monkeypatch, found_in):
    """Nova finishes a confirmation that the scaler gave up on."""
    config, cli, clock = site
    reach(site, "confirm")
    with monkeypatch.context() as patch:
        patch.setattr(cli, "settle", lambda action: (_ for _ in ()).throw(sc.Deferred("timed out")))
        tick(site)
        cli.nova[6] = "confirming"
        clock.now += 601
        for _ in range(3):  # Nothing may be reverted while Nova confirms.
            assert "confirming" in tick(site) and phase(site) == "confirm"
        assert Path(config["failure_file"]).exists(), "tell the operator, but keep following Nova"
        if found_in != "confirm":
            state = json.loads(Path(config["state_file"]).read_bytes()) | {"phase": found_in}
            Path(config["state_file"]).write_text(json.dumps(state))
    cli.observed, cli.nova[6] = ("ACTIVE", "compute-b", "large"), "confirmed"
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-b", "large") and cli.running and not cli.held
    assert "revert" not in cli.events and cli.events.count("resize") == 1
    assert yaml.safe_load(Path(config["globals_file"]).read_text())["palimpsest_build_worker_capacity"] == "large"


def test_automatic_confirmation_before_the_setup_goes_forward(site):
    _, cli, _ = site
    reach(site, "prepare")
    cli.observed, cli.nova[6] = ("ACTIVE", "compute-b", "large"), "confirmed"
    cli.fail_configure = True
    assert "reconfigure failed" in "".join(tick(site) for _ in range(2))
    finish(site)
    assert cli.running and not cli.held and cli.events.count("reconfigure") == 2


def test_failed_nova_migration_restores_without_waiting_for_the_deadline(site):
    config, cli, _ = site
    reach(site, "steer")
    cli.outcome = "silent"
    tick(site)
    assert "no outcome yet" in tick(site)
    cli.nova[6], cli.rows[6] = "error", cli.row("compute-a", None)
    finish(site)
    assert cli.running and not cli.held and "revert" not in cli.events
    assert Path(config["globals_file"]).read_text() == "# first profile\n"


def test_unreachable_destination_is_reverted_after_the_deadline(site, monkeypatch):
    _, cli, clock = site
    reach(site, "prepare")
    real = cli.guest

    def unreachable(action, mode, transition):
        if cli.observed[0] == "VERIFY_RESIZE":
            raise sc.Deferred("guest failed")
        return real(action, mode, transition)

    monkeypatch.setattr(cli, "guest", unreachable)
    clock.now += 601
    tick(site)
    assert phase(site) == "revert"
    assert "guest failed" in tick(site) and "revert" not in cli.events
    clock.now += 601
    finish(site)
    assert cli.running and not cli.held and cli.observed == ("ACTIVE", "compute-a", "small")


def test_guest_that_refuses_is_not_an_unreachable_one(site):
    _, cli, clock = site
    reach(site, "prepare")
    clock.now += 601
    cli.held = "somebody else"
    for _ in range(4):
        assert "revert" not in cli.events
        tick(site)
        clock.now += 601


@pytest.mark.parametrize("at", ["steer", "restore"])
def test_missing_container_is_recreated(site, at):
    _, cli, _ = site
    if at == "restore":
        cli.fail_configure = True
    reach(site, at)
    cli.absent, cli.running = True, False
    cli.jobs["queued_large"] = 0
    finish(site)
    assert cli.running and not cli.absent and not cli.held
    assert cli.events.count("reconfigure") >= 1


def test_large_job_is_not_starved_by_small_ones(site):
    _, cli, clock = site
    cli.jobs.update(queued_small=5, queued_large=1, running=1)
    cli.busy = True
    for _ in range(20):
        assert "finishing a job" in tick(site)
        clock.now += 30
        assert cli.held, "no further small job may be claimed"
    cli.busy, cli.jobs["running"] = False, 0
    finish(site)
    assert cli.observed[-1] == "large"


def test_drain_is_bounded(site):
    _, cli, clock = site
    cli.busy = True
    tick(site)
    clock.now += 5401
    assert "could not be drained" in tick(site) and phase(site) == "cancel"
    tick(site)
    assert cli.running and not cli.held


def test_small_needs_capacity_support_of_every_replica(site):
    config, cli, clock = site
    cli.old_replicas = {config["hub_replicas"][1]}
    finish(site)  # Growing is always safe.
    cli.jobs["queued_large"] = 0
    clock.now += 1800
    assert "replica 2 does not report" in tick(site) and cli.asked == config["hub_replicas"]
    assert not phase(site) and not cli.held
    cli.old_replicas = set()
    reach(site, "steer")
    cli.old_replicas = {config["hub_replicas"][0]}  # A rollback of one replica during the drain.
    assert "replica 1 does not report" in tick(site)
    assert cli.events.count("resize") == 1 and cli.running and not cli.held
    config["hub_replicas"] = []
    clock.now += 5000
    assert "does not list" in tick(site)


def alive(pid):
    listing = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(listing) and not listing.startswith("Z")


def test_process_listing_survives_arguments_that_are_not_utf8(tmp_path, monkeypatch):
    fake = tmp_path / "ps"
    fake.write_text("#!/bin/sh\nprintf '1 0 init\\n7 1 job \\342x\\n'\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    assert [(pid, parent) for pid, parent, _ in sc.processes()] == [(1, 0), (7, 1)]


def test_timed_out_command_ends_with_its_detached_children(site, tmp_path):
    config, _, _ = site
    try:
        list(sc.processes())
    except OSError:
        pytest.skip("this sandbox may not run ps")
    pids = tmp_path / "pids"
    child = "import os,signal,time; os.setsid(); signal.signal(signal.SIGTERM, signal.SIG_IGN); "
    child += f"open({str(pids)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    parent = f"import subprocess,sys; subprocess.run([sys.executable, '-c', {child!r}])"
    operator = sc.Operator(config)
    real, sc.end_processes.__defaults__ = sc.end_processes.__defaults__, (1,)
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            operator.cli([sys.executable, "-c", parent], timeout=3)
    finally:
        sc.end_processes.__defaults__ = real
    assert not alive(pids.read_text())


def test_commands_return_json_and_pass_the_transition(site, tmp_path):
    config, _, _ = site
    seen = tmp_path / "seen"
    config["reconfigure_command"] = ["sh", "-c", f'echo "$PALIMPSEST_BUILD_AUTOSCALE_TRANSITION" > "{seen}"']
    operator = sc.Operator(config)
    operator.reconfigure("abc")
    assert seen.read_text() == "abc\n"
    assert operator.cli(["echo", "[1]"], output=True) == [1]
    with pytest.raises(sc.Deferred, match="false failed"):
        operator.cli(["false"])


def test_main_reports_and_keeps_the_lock_exclusive(site, tmp_path, monkeypatch, capsys):
    config, _, _ = site
    source = tmp_path / "config.json"
    source.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source)])
    monkeypatch.setattr(sc.Operator, "kolla_running", lambda self: False)
    monkeypatch.setattr(
        sc.Operator, "server", lambda self, **kwargs: (_ for _ in ()).throw(ValueError("secret response"))
    )
    sc.main()
    assert capsys.readouterr().out == "deferred: ValueError\n"
    with open(config["lock_file"]) as holder:
        sc.fcntl.flock(holder, sc.fcntl.LOCK_EX)
        sc.main()
        assert "already running" in capsys.readouterr().out
        monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source), "--resolve", "abc"])
        with pytest.raises(SystemExit):
            sc.main()
    with pytest.raises(SystemExit):
        sc.main()
    assert "no such transition" in capsys.readouterr().out


def test_alert_fails_the_unit(site, tmp_path, monkeypatch, capsys):
    source = tmp_path / "config.json"
    source.write_text(json.dumps(site[0]))
    monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source)])
    monkeypatch.setattr(sc.Scaler, "run", lambda self: f"{sc.ATTENTION}: look")
    with pytest.raises(SystemExit) as stopped:
        sc.main()
    assert stopped.value.code == 1 and capsys.readouterr().out == "operator needed: look\n"


# Finding 1: an ambiguous submission stays fenced until its outcome is proven.


def test_a_late_resize_finds_the_worker_still_fenced(site):
    """No answer, nothing visible in Nova, any amount of time: the request may still arrive."""
    _, cli, clock = site
    reach(site, "steer")
    cli.answers = "late"
    tick(site)
    fenced_with_an_alert(site)
    cli.submitted(cli.late)
    fenced_with_an_alert(site)  # Nor can it be proven to be ours now.
    settled_by_the_operator(site)
    assert cli.events.count("resize") == 1 and cli.observed == ("ACTIVE", "compute-b", "large")


@pytest.mark.parametrize("nova", ["unchanged", "resized"])
def test_operator_disposition_continues_with_the_server_there_is(site, nova):
    config, cli, clock = site
    reach(site, "steer")
    cli.answers = "late"
    tick(site)
    fenced_with_an_alert(site)
    with pytest.raises(sc.Unsafe, match="no such transition"):
        resolve(site, "another")
    cli.orphan = True
    with pytest.raises(sc.Unsafe, match="still running"):
        resolve(site)
    cli.orphan, cli.late = False, None
    if nova == "resized":
        cli.foreign("ACTIVE")
    settled_by_the_operator(site)
    assert cli.observed[-1] == ("large" if nova == "resized" else "small")
    assert "latched" in tick(site), "the operator removes the failure file separately"


def test_disposition_is_no_blank_cheque(site):
    """What happens in Nova after it is foreign again."""
    _, cli, _ = site
    reach(site, "steer")
    cli.answers = "late"
    tick(site)
    cli.late = None
    resolve(site)
    cli.foreign()
    fenced_with_an_alert(site)


@pytest.mark.parametrize("status", [400, 403, 404, 409, 413])
def test_a_refused_resize_returns_the_worker_at_once(site, status):
    config, cli, _ = site
    reach(site, "steer")
    cli.refuse = status
    finish(site)
    assert cli.running and not cli.held and cli.observed == ("ACTIVE", "compute-a", "small")
    assert not Path(config["failure_file"]).exists()


@pytest.mark.parametrize("status", [401, 408, 429, 500, 502, 503, 504])
def test_other_errors_prove_nothing(site, status):
    _, cli, clock = site
    reach(site, "steer")
    cli.refuse = status
    tick(site)
    for _ in range(3):
        clock.now += 5000
        tick(site)
    assert cli.held and phase(site) == "resize" and Path(site[0]["failure_file"]).exists()


def test_lost_answer_with_a_known_request_id_is_followed_in_nova(site):
    """A gateway error after Nova accepted the request: its id identifies the action."""
    _, cli, _ = site
    reach(site, "steer")
    cli.resize = lambda mode: ("unknown", [request(cli.submitted(mode))]) if cli.events.append("resize") is None else 0
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-b", "large") and cli.running


def test_accepted_resize_that_nova_does_not_show_is_reported_but_kept(site):
    config, cli, clock = site
    reach(site, "steer")
    cli.outcome = "silent"
    tick(site)
    cli.nova_actions.pop(request(6))
    assert "no outcome yet" in tick(site) and not Path(config["failure_file"]).exists()
    clock.now += 601
    assert tick(site).startswith(sc.ATTENTION) and cli.held and phase(site) == "resize"


POST = "REQ: curl -g -i -X POST https://n/v2.1/abc/servers/server/action -H 'A: b'"
OTHER_POST = "REQ: curl -g -i -X POST https://n/v2.1/abc/servers/another/action -H 'A: b'"
ID, SECOND = request(1), request(2)


@pytest.mark.parametrize(
    "lines,expected",
    [
        (["REQ: curl -g -i -X GET https://n", "RESP: [200] x"], ("rejected", [])),
        (["Making authentication request to https://k", "Failed"], ("rejected", [])),
        ([OTHER_POST, "RESP: [202] x"], ("rejected", [])),
        (["", "no debug log at all"], ("unknown", [])),
        ([POST], ("unknown", [])),
        ([POST, f"RESP: [202] x-openstack-request-id: {ID}", f"used request id {ID}"], ("accepted", [ID])),
        ([POST, f"RESP: [202] x: {ID}", "REQ: curl -X GET https://n", f"RESP: [200] x: {SECOND}"], ("accepted", [ID])),
        ([POST, f"RESP: [409] x: {ID}"], ("rejected", [ID])),
        # keystoneauth repeats a request after a 401 without logging it again.
        ([POST, f"RESP: [401] x: {ID}"], ("unknown", [ID])),
        ([POST, f"RESP: [401] x: {ID}", f"RESP: [202] x: {SECOND}"], ("accepted", [ID, SECOND])),
        ([POST, f"RESP: [401] x: {ID}", f"RESP: [409] x: {SECOND}"], ("rejected", [ID, SECOND])),
        ([POST, "RESP: [503] x", f"RESP: [409] x: {ID}"], ("unknown", [ID])),
        ([POST, POST, f"RESP: [409] x: {ID}"], ("unknown", [ID])),
        ([POST, f"RESP: [504] x: {ID}"], ("unknown", [ID])),
    ],
)
def test_the_client_log_proves_an_outcome_or_nothing(lines, expected):
    assert sc.submission("\n".join(lines), "server") == expected


def test_resize_reads_the_log_of_the_real_command(site, tmp_path, monkeypatch):
    config, _, _ = site
    client = tmp_path / "client"
    client.write_text(f'#!/bin/sh\necho "$*" >&2\necho "{POST}" >&2\necho \'RESP: [409] x\' >&2\nexit 1\n')
    client.chmod(0o755)
    config["openstack"] = [str(client)]
    assert sc.Operator(config).resize("large") == ("rejected", [])
    config["openstack"] = [str(tmp_path / "missing")]
    assert sc.Operator(config).resize("large") == ("rejected", []), "it never started"
    client.write_text(f'#!/bin/sh\necho "{POST}" >&2\nsleep 30\n')
    config["openstack"] = [str(client)]
    operator, real = sc.Operator(config), sc.Operator.cli
    monkeypatch.setattr(operator, "cli", lambda argv, log: real(operator, argv, timeout=1, log=log))
    assert operator.resize("large") == ("unknown", [])  # Also where ps is unavailable: it may still run.


# Finding 2: only a migration proven to be ours is ever touched.


@pytest.mark.parametrize("at", ["resize", "prepare", "configure", "verify", "confirm", "release", "revert", "restore"])
def test_foreign_operation_is_neither_touched_nor_settled(site, at):
    _, cli, _ = site
    if at in ("revert", "restore"):
        cli.fail_configure = True
    if at == "resize":
        reach(site, "steer")
        cli.refuse = 409  # Because the other one came first.
        cli.foreign()
        real, cli.observed = cli.observed, cli.source
        servers = iter([cli.source, cli.source])
        show = cli.server
        cli.server = lambda: next(servers, None) or show()
        tick(site)
        cli.observed = real
    else:
        reach(site, at)
        cli.act("resize", "compute-c")
        cli.observed = ("VERIFY_RESIZE", "compute-c", "large")
    fenced_with_an_alert(site)


@pytest.mark.parametrize(
    "change",
    [
        {"Type": "migration"},
        {"Source Compute": "compute-c"},
        {"Dest Compute": "compute-c"},
        {"Old Flavor": 7, "New Flavor": 7},
        {"replaced": True},
        {"flavor": "small"},
    ],
    ids=lambda change: next(iter(change)),
)
@pytest.mark.parametrize("when", ["before", "after"])
def test_every_part_of_the_migration_identity_counts(site, change, when):
    _, cli, _ = site
    reach(site, "resize" if when == "before" else "confirm")
    if "replaced" in change:
        cli.act("resize", "compute-b")
    elif "flavor" in change:
        cli.observed = (*cli.observed[:2], "small")
    else:
        cli.rows[6] |= change
    fenced_with_an_alert(site)


def test_identity_is_saved_before_the_guest_is_touched(site):
    config, cli, _ = site
    reach(site, "prepare")
    assert json.loads(Path(config["state_file"]).read_bytes())["migration"] == {
        "id": 6,
        "uuid": "migration-6",
        "type": "resize",
        "source": "compute-a",
        "dest": "compute-b",
        "old_flavor": 1,
        "new_flavor": 2,
    }
    cli.nova.pop(6)
    fenced_with_an_alert(site)


@pytest.mark.parametrize("action", ["confirm", "revert"])
def test_identity_is_checked_again_directly_before_nova_settles(site, action):
    """The probe or the stop of the worker takes a while; confirm and revert name no migration."""
    _, cli, _ = site
    cli.fail_configure = action == "revert"
    reach(site, action)
    real = cli.guest

    def slow(*args):
        answer = real(*args)
        cli.act("resize", "compute-b")
        return answer

    cli.guest = slow
    tick(site)
    cli.guest = real
    fenced_with_an_alert(site)


def test_scheduler_retry_inside_our_request_is_ours(site):
    _, cli, _ = site
    reach(site, "resize")
    cli.nova = {**cli.nova, 6: "error", 7: "finished"}
    cli.rows[7], cli.ours = cli.rows[6], {6, 7}
    finish(site)
    assert cli.observed == ("ACTIVE", "compute-b", "large")


def test_foreign_resize_with_the_same_parameters_is_not_adopted(site):
    """Our request never arrived; somebody else chose the same flavor and host."""
    _, cli, _ = site
    reach(site, "steer")
    cli.answers = "late"
    tick(site)
    cli.late = None
    cli.foreign()
    fenced_with_an_alert(site)


# Finding 3: the release is an intent of its own.


@pytest.mark.parametrize("direction", ["grow", "back"])
@pytest.mark.parametrize("late", [False, True])
def test_lost_release_receipt_is_recovered_without_a_hold(site, monkeypatch, direction, late):
    config, cli, clock = site
    cli.fail_configure = direction == "back"
    lost = lose_receipt(cli, monkeypatch, "guest", "release")
    for _ in range(12):
        if "receipt lost" in tick(site):
            break
    assert lost and cli.held is None and phase(site) == "unhold"
    # Meanwhile the worker claims, and may not answer or match any more.
    cli.verify, cli.sequence = False, 50
    if late:
        clock.now += 100000
    before = cli.events.count("reconfigure")
    assert tick(site) == "resize state: complete"
    assert cli.events.count("reconfigure") == before and cli.running
    assert not Path(config["failure_file"]).exists()


def test_release_that_never_happened_is_repeated_or_set_up_again(site):
    config, cli, clock = site
    reach(site, "release")
    real = cli.guest
    cli.guest = lambda action, *args: (
        (_ for _ in ()).throw(sc.Waiting("not ready")) if action == "release" else real(action, *args)
    )
    assert "not ready" in tick(site) and phase(site) == "unhold" and cli.held
    clock.now += 601
    tick(site)
    assert phase(site) == "prepare" and Path(config["failure_file"]).exists()
    cli.guest = real
    finish(site)
    assert cli.running and not cli.held


# Finding 4: completion and latch are one write.


def test_latch_survives_a_crash_right_after_the_completion(site, monkeypatch):
    config, cli, clock = site
    cli.refuse = 409
    for _ in range(2):
        reach(site, "resize")
        finish(site)
        clock.now += 13
    real = sc.write_json

    def crash(path, value):
        real(path, value)
        if path.name == "state_file" and value.get("failures") == 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(sc, "write_json", crash)
    with pytest.raises(KeyboardInterrupt):
        for _ in range(12):
            tick(site)
    monkeypatch.setattr(sc, "write_json", real)
    clock.now += 13
    assert "latched" in tick(site) and not phase(site)
    Path(config["failure_file"]).unlink()
    cli.refuse = None
    finish(site)
    assert cli.observed[-1] == "large"


# Every crash and every lost answer, in both directions and on the way back.


class Fault:
    """Interrupts the scaler around its n-th state write or external call."""

    def __init__(self, cli, monkeypatch):
        self.count, self.at, self.kind, self.fired = 0, None, None, None
        real_atomic, real_calls = sc.atomic, {name: getattr(cli, name) for name in ("cli", "fetch", "demand")}

        def around(name, real, durable=False):
            def call(*args, **kwargs):
                self.count += 1
                here = self.count == self.at
                if here:
                    self.fired = f"{name} {args[0] if args else ''}"
                if here and self.kind == "crash-before":
                    raise KeyboardInterrupt
                result = real(*args, **kwargs)
                if here and self.kind == "crash-after":
                    raise KeyboardInterrupt
                if here and self.kind == "lost-answer" and not durable:
                    raise sc.Deferred("answer lost")
                return result

            return call

        monkeypatch.setattr(sc, "atomic", around("write", real_atomic, durable=True))
        for name, real in real_calls.items():
            monkeypatch.setattr(cli, name, around(name, real))


def serving(site):
    config, cli, _ = site
    text = Path(config["globals_file"]).read_text()
    return (
        not phase(site)
        and cli.observed[0] == "ACTIVE"
        and cli.running
        and not cli.held
        and cli.members == {"compute-a", "compute-b"}
        and ('capacity: "large"' in text) == (cli.observed[-1] == "large")
    )


@pytest.mark.parametrize("kind", ["crash-before", "crash-after", "lost-answer"])
@pytest.mark.parametrize("scenario", ["grow", "shrink", "back"])
def test_every_interruption_ends_serving_or_fenced(scenario, kind, tmp_path):
    """FakeCLI itself asserts that nothing is resized, reconfigured, confirmed or reverted without the hold, that no
    foreign migration is settled, and that the hold never goes while Nova is not settled."""
    outcomes, at = {"serving": 0, "fenced": 0}, 0
    while True:
        at += 1
        root = tmp_path / str(at)
        root.mkdir()
        with pytest.MonkeyPatch.context() as patch:
            site = config, cli, clock = make_site(root)
            if scenario == "shrink":
                finish(site)
                cli.jobs["queued_large"] = 0
                clock.now += 1800
            cli.fail_configure = scenario == "back"
            submissions = cli.events.count("resize")
            fault = Fault(cli, patch)
            fault.at, fault.kind = at, kind
            note = ""
            for _ in range(60):
                try:
                    note = tick(site)
                except (KeyboardInterrupt, sc.Deferred):  # main() reports the latter; nothing has started then.
                    note = "crashed"
                assert cli.held or not cli.in_progress(), fault.fired
                over = note != "crashed" or cli.events.count("resize") > submissions
                if note.startswith(sc.ATTENTION) or (over and not phase(site)):
                    break
                clock.now += 30
            assert cli.events.count("resize") <= submissions + 1, fault.fired
            if fault.fired is None:
                assert serving(site) and at > 50, "the whole transition was interrupted at every step"
                break
            if note.startswith(sc.ATTENTION):
                outcomes["fenced"] += 1
                fenced_with_an_alert(site)
                settled_by_the_operator(site)
            else:
                outcomes["serving"] += 1
            assert serving(site), (fault.fired, note)
    # Only the moments between the submission and its saved answer are undecidable.
    assert outcomes["fenced"] == (0 if kind == "lost-answer" else 2) and outcomes["serving"] > 50, outcomes


def test_existing_latch_fails_every_invocation(site, tmp_path, monkeypatch, capsys):
    config, cli, _ = site
    source = tmp_path / "config.json"
    source.write_text(json.dumps(config))
    monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source)])
    monkeypatch.setattr(sc, "Operator", lambda _: cli)
    Path(config["failure_file"]).write_text('{"reason": "inspect me"}')
    for kolla in (False, True):
        cli.kolla = kolla
        with pytest.raises(SystemExit) as stopped:
            sc.main()
        assert stopped.value.code == 1 and "latched" in capsys.readouterr().out
    assert not cli.events


def test_hung_kolla_cannot_hide_a_pending_deadline(site):
    config, cli, clock = site
    reach(site, "configure")
    cli.kolla = True
    before = list(cli.events)
    assert "Kolla/Ansible running" in tick(site)
    clock.now += config.get("transition_timeout", 600)
    for _ in range(2):
        assert tick(site).startswith(sc.ATTENTION)
        assert json.loads(Path(config["failure_file"]).read_text())["reason"].count("Kolla/Ansible") == 1
        assert phase(site) == "configure" and cli.held and cli.events == before


@pytest.mark.parametrize("status", ["ERROR", "VERIFY_RESIZE"])
def test_idle_nova_status_is_a_lasting_alert(site, status):
    config, cli, _ = site
    cli.observed = (status, *cli.observed[1:])
    assert tick(site).startswith(sc.ATTENTION)
    assert status in Path(config["failure_file"]).read_text()
    assert tick(site).startswith(sc.ATTENTION) and not cli.events


@pytest.mark.parametrize("where", ["idle", "steer"])
def test_old_role_lock_alerts_without_touching_the_worker(site, where, monkeypatch):
    config, cli, _ = site
    config["role_lock_alert_seconds"] = 20
    if where == "steer":
        reach(site, where)
    real, age = cli.guest_answer, 19

    def locked(action, *args):
        if action in ("health", "role-status"):
            return {"busy": "a Kolla run is working on the worker container", "role_age": age}
        return real(action, *args)

    monkeypatch.setattr(cli, "guest_answer", locked)
    cli.kolla = True  # The local process must not hide the remote role lock.
    before = list(cli.events)
    assert tick(site).startswith("deferred") and not Path(config["failure_file"]).exists()
    age += 1
    assert tick(site).startswith(sc.ATTENTION)
    assert "role.lock" in Path(config["failure_file"]).read_text()
    assert cli.events == before


def test_timeout_without_post_is_not_a_rejection(site, monkeypatch):
    _, cli, _ = site
    reach(site, "steer")
    real = cli.cli

    def timeout(argv, *, log=None, **kwargs):
        if log is None:
            return real(argv, **kwargs)
        log.write(b"Making authentication request\n")
        raise sc.subprocess.TimeoutExpired(argv, 45)

    monkeypatch.setattr(cli, "cli", timeout)
    tick(site)
    fenced_with_an_alert(site)


@pytest.mark.parametrize("wrapper", [["docker", "exec", "container", "openstack"], ["/usr/bin/ssh", "example"]])
def test_config_rejects_obvious_openstack_wrappers(site, wrapper):
    with pytest.raises(sc.Unsafe, match="direct"):
        sc.Operator(site[0] | {"openstack": wrapper})


def test_empty_resolve_does_not_run_scaler(site, tmp_path, monkeypatch, capsys):
    source = tmp_path / "config.json"
    source.write_text(json.dumps(site[0]))
    monkeypatch.setattr(sys, "argv", ["build_autoscale.py", str(source), "--resolve", ""])
    monkeypatch.setattr(sc.Scaler, "run", lambda self: pytest.fail("normal scaler ran"))
    with pytest.raises(SystemExit) as stopped:
        sc.main()
    assert stopped.value.code and "empty" in capsys.readouterr().err


def test_resolve_waits_from_submission_and_shows_latest_nova_records(site, capsys):
    config, cli, clock = site
    config["resolve_min_seconds"] = 40
    cli.answers = "late"
    reach(site, "resize")
    state = json.loads(Path(config["state_file"]).read_text())
    assert state["submitted_at"] == clock.now
    cli.late = None
    clock.now += 39
    scaler = sc.Scaler(config, cli, clock)
    with pytest.raises(sc.Unsafe, match="too early"):
        scaler.resolve(state["id"])
    diagnostics = capsys.readouterr().out
    assert "latest Nova action" in diagnostics and request(5) in diagnostics
    assert "latest Nova migration" in diagnostics and '"id": 5' in diagnostics
    assert phase(site) == "resize" and cli.held
    clock.now += 1
    assert sc.Scaler(config, cli, clock).resolve(state["id"]).startswith("resolved")


@pytest.mark.parametrize("held,running", [("other", True), (None, False)])
def test_idle_worker_health_is_checked_even_without_demand(site, held, running):
    config, cli, _ = site
    cli.jobs["queued_large"] = 0
    cli.held, cli.running = held, running
    assert tick(site).startswith(sc.ATTENTION)
    assert ("hold" if held else "not running") in Path(config["failure_file"]).read_text()
    assert not cli.events


def test_cancel_does_not_report_running_after_lost_receipt_and_container_stop(site, monkeypatch):
    config, cli, _ = site
    reach(site, "steer")
    cli.jobs["queued_large"] = 0
    lose_receipt(cli, monkeypatch, "guest", "cancel")
    assert "receipt lost" in tick(site)
    assert not cli.held and cli.running
    cli.running = False
    for _ in range(2):
        assert tick(site).startswith(sc.ATTENTION)
        assert "not running" in Path(config["failure_file"]).read_text()
        assert phase(site) == "cancel" and "resize" not in cli.events


def test_clearing_failure_file_starts_a_new_failure_streak(site):
    config, cli, clock = site
    config["max_failures"] = 2
    cli.refuse = 409
    for _ in range(2):
        finish(site)
        clock.now += 13
    failure = Path(config["failure_file"])
    failure.unlink()
    finish(site)
    assert not failure.exists()


@pytest.mark.parametrize("kind", ["crash-before", "crash-after"])
@pytest.mark.parametrize("blocker", ["playbook", "role-reboot", "orphan-hold", "cancel-stopped"])
def test_alert_publication_is_crash_safe(site, monkeypatch, kind, blocker):
    config, cli, clock = site
    if blocker == "playbook":
        reach(site, "configure")
        cli.kolla = True
        clock.now += 600
    elif blocker == "role-reboot":
        reach(site, "configure")
        real_guest = cli.guest_answer

        def stale(action, *args):
            if action == "configure-check":
                return {"busy": "role locked", "stale_role_lock": True}
            return real_guest(action, *args)

        monkeypatch.setattr(cli, "guest_answer", stale)
    elif blocker == "orphan-hold":
        cli.held = "unknown"
    else:
        reach(site, "steer")
        cli.jobs["queued_large"] = 0
        lose_receipt(cli, monkeypatch, "guest", "cancel")
        assert "receipt lost" in tick(site)
        cli.running = False
    failure = Path(config["failure_file"])
    real = sc.atomic

    def interrupt(path, data):
        if path != failure or kind == "crash-after":
            real(path, data)
        if path == failure:
            raise KeyboardInterrupt

    before = (phase(site), cli.held, cli.running, cli.sequence, list(cli.events))
    with monkeypatch.context() as patch:
        patch.setattr(sc, "atomic", interrupt)
        with pytest.raises(KeyboardInterrupt):
            tick(site)
    for _ in range(2):
        assert tick(site).startswith(sc.ATTENTION) and failure.is_file()
        assert (phase(site), cli.held, cli.running, cli.sequence, cli.events) == before


@pytest.mark.parametrize("when", ["before", "after"])
def test_crash_publishing_failure_resets_the_streak_on_restart(site, monkeypatch, when):
    config, cli, clock = site
    config["max_failures"] = 2
    cli.refuse = 409
    finish(site)
    clock.now += 13
    real = sc.write_json
    failure = Path(config["failure_file"])

    def interrupt(path, value):
        if path != failure or when == "after":
            real(path, value)
        if path == failure:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(sc, "write_json", interrupt)
        with pytest.raises(KeyboardInterrupt):
            finish(site)
    assert "latched" in tick(site)
    failure.unlink()
    clock.now += 13
    finish(site)
    assert not failure.exists()


def test_resolve_legacy_state_starts_its_wait_on_first_attempt(site):
    config, cli, clock = site
    config["resolve_min_seconds"] = 10
    cli.answers = "late"
    reach(site, "resize")
    cli.late = None
    path = Path(config["state_file"])
    state = json.loads(path.read_text())
    del state["submitted_at"], state["submission_ended_at"]
    sc.write_json(path, state)
    for seconds in (0, 9):
        clock.now += seconds
        with pytest.raises(sc.Unsafe, match="too early"):
            sc.Scaler(config, cli, clock).resolve(state["id"])
        assert phase(site) == "resize" and cli.held
    clock.now += 1
    assert sc.Scaler(config, cli, clock).resolve(state["id"]).startswith("resolved")
