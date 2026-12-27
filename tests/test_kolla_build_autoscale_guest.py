"""The worker VM side of the build scaler, on real files and locks with Docker and systemd modelled."""

import fcntl
import json
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "deploy/kolla/operator"))
import build_autoscale as sc
import build_autoscale_guest as module

CHANNEL = "57440000-0000-4000-8000-000000000000"
OTHER = "57440000-0000-4000-8000-000000000001"
ME, SIZES = "transition-1", {mode: (p.scratch_bytes, p.tmpfs_gib, p.image_gib) for mode, p in sc.DEFAULTS.items()}


class VM(module.Guest):
    """One container, whose worker answers challenges unless told otherwise."""

    def __init__(self, tmp_path, mode="small", transition=ME):
        self.root = tmp_path
        config = {
            "work_path": str(tmp_path / "work"),
            "control_path": str(tmp_path / "control"),
            "ram_path": str(tmp_path / "ram"),
            "docker": ["docker"],
            "container": "worker",
            "docker_service": "docker.service",
            "storage_service": "ram.service",
            "probe_seconds": 1,
        }
        super().__init__(config, transition, *SIZES[mode])
        self.calls, self.others = [], []
        self.docker, self.docker_unit = "up", "active"
        self.starts, self.answers, self.capacity = 1, True, mode
        self.container = {
            "Id": "c1",
            "State": {"Running": True, "StartedAt": "start-1"},
            "HostConfig": {"Memory": sc.DEFAULTS[mode].memory_gib * sc.GIB},
            "Mounts": [{"Source": str(self.control), "Destination": "/run/ctl", "RW": True}],
        }
        self.set_env(mode)

    def boot_id(self):
        return "test-boot"

    def set_env(self, mode):
        self.container["Config"] = {
            "Env": [
                "PALIMPSEST_HUB_BUILD_WORKER_CONTROL_PATH=/run/ctl",
                f"PALIMPSEST_HUB_BUILD_WORKER_CAPACITY={mode}",
                f"PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES={SIZES[mode][0]}",
            ]
        }

    def write_hold(self, challenge=None):
        super().write_hold(challenge)
        if challenge and self.answers and self.container and self.container["State"]["Running"]:
            value = json.loads(self.journal.read_text())
            value["sequence"] += 1
            self.journal.write_text(json.dumps(value))
            probe = {"challenge": challenge, "capacity": self.capacity, "channel": value["channel"]}
            (self.control / "probe.json").write_text(json.dumps(probe | {"sequence": value["sequence"]}))
            if self.answers == "then-restart":
                self.container["State"]["StartedAt"] = "start-2"

    def cmd(self, *args, timeout=45):
        self.calls.append(args)
        if args[0] == "docker":
            if self.docker != "up":
                raise module.Unsafe("docker failed on the worker VM")
            if args[1] == "ps":
                return "x9 worker-other\n" + (f"{self.container['Id']} worker\n" if self.container else "")
            assert args[-1] == "c1"
            if args[1] == "inspect":
                return json.dumps([self.container])
            self.container["State"]["Running"] = args[1] == "start"
        elif args == ("systemctl", "start", "ram.service"):
            (self.work / ".palimpsest-mode").write_text(self.mode.read_text().split()[0])
        elif args == ("systemctl", "start", "docker.service"):
            self.docker, self.docker_unit = "up", "active"
        elif args[:2] == ("systemctl", "show"):
            return self.docker_unit + "\n"
        elif args[0] == "ps":
            import os

            own = f"{os.getpid()} 40 python3 /root/.ansible/tmp/ansible-tmp-1/AnsiballZ_command.py\n40 1 sshd\n"
            return own + "".join(f"{900 + n} 1 {line}\n" for n, line in enumerate(self.others))
        elif args[0] == "losetup":
            return str(self.root / "ram/work.img")
        elif args[0] == "findmnt":
            path, ram = args[3], (self.work / ".palimpsest-mode").read_text().strip() == "ram"
            entry = {"target": "/", "source": "/dev/vda1", "fstype": "ext4"}
            if path == str(self.work) and ram:
                entry = {"target": path, "source": "/dev/loop0", "fstype": "ext4"}
            elif path == str(self.root / "ram"):
                entry = {"target": path, "source": "tmpfs", "fstype": "tmpfs"}
            columns = args[args.index("-o") + 1].lower().split(",")
            return json.dumps({"filesystems": [{key: entry[key] for key in columns}]})
        return ""


@pytest.fixture
def vm(tmp_path, monkeypatch):
    (tmp_path / "work").mkdir()
    (tmp_path / "control/journal").mkdir(parents=True)
    for name, content in {
        "work/.palimpsest-mode": "disk\n",
        "control/mode": "disk\n",
        "control/channel": CHANNEL + "\n",
        "control/gate.lock": "",
        "control/journal/worker.lock": "",
        "control/journal/worker.json": json.dumps({"phase": "idle", "channel": CHANNEL, "sequence": 7}),
    }.items():
        (tmp_path / name).write_text(content)
    space = {"free": sc.DEFAULTS["large"].scratch_bytes}
    monkeypatch.setattr(module.shutil, "disk_usage", lambda path: type("Usage", (), space))
    machine = VM(tmp_path)
    machine.space = space
    return machine


def fenced(sequence=7, absent=False):
    return {
        "phase": "idle",
        "channel": CHANNEL,
        "sequence": sequence,
        "held": True,
        "running": False,
        "absent": absent,
    }


class Locked:
    def __init__(self, path, kind=fcntl.LOCK_SH):
        self.file, self.kind = open(path), kind

    def __enter__(self):
        fcntl.flock(self.file, self.kind)

    def __exit__(self, *_):
        self.file.close()


def test_drain_blocks_new_claims_while_a_job_runs_and_stops_at_its_end(vm):
    with Locked(vm.control / "gate.lock"):
        assert vm.run("drain", "small") == {"busy": "the worker is finishing a job"}
        assert vm.owner() == ME, "the intent must be durable before the job ends"
    assert vm.container["State"]["Running"]
    assert vm.run("drain", "small") == fenced() == vm.run("fenced", "small")
    assert vm.run("cancel", "small") == {"held": False} == vm.run("cancel", "small")
    assert vm.container["State"]["Running"] and not vm.hold.exists()


def test_holds_of_others_are_respected(vm):
    vm.hold.write_text("maintenance\n")
    assert "operator" in vm.run("drain", "small")["busy"]
    vm.hold.write_text(json.dumps({"transition": "another"}))
    for action in ("drain", "fenced", "stop", "cancel", "prepare", "release"):
        assert "does not belong" in vm.run(action, "small")["refused"], action
    assert vm.container["State"]["Running"] and vm.owner() == "another"
    vm.hold.unlink()
    for action in ("fenced", "stop", "prepare"):
        assert "refused" in vm.run(action, "small")


def test_unsettled_journal_is_settled_by_the_held_worker(vm):
    vm.journal.write_text(json.dumps({"phase": "executing", "channel": CHANNEL, "sequence": 7}))
    assert vm.run("drain", "small") == {"busy": "the worker journal is not settled"}
    vm.journal.write_text(json.dumps({"phase": "claim_pending", "channel": CHANNEL, "sequence": 7}))
    assert "busy" in vm.run("drain", "small"), "before the drain a pending claim may be a real job"
    # Afterwards it can only be a probe that a power loss interrupted.
    assert vm.run("stop", "small") == fenced() | {"phase": "claim_pending"}


def test_absent_container_is_not_an_unavailable_docker(vm):
    assert vm.run("drain", "small") == fenced()
    vm.container = None
    assert vm.run("stop", "small") == fenced(absent=True) == vm.run("fenced", "small")
    assert vm.run("prepare", "small") == {"storage": "disk"}
    vm.transition, vm.ram_sizes = ME, SIZES["large"][1:]
    assert vm.run("prepare", "large") == {"storage": "ram"}
    assert vm.run("cancel", "small") == {"held": True, "absent": True} and vm.hold.exists()
    vm.docker = "error"
    for action in ("stop", "fenced", "status"):
        assert "docker failed" in vm.run(action, "small")["refused"], action
    # Its unit is down because of the old RAM layout: the worker's own lock tells whether it still runs.
    vm.docker_unit = "inactive"
    assert vm.run("stop", "small") == fenced()
    with Locked(vm.journal.with_name("worker.lock"), fcntl.LOCK_EX):
        assert "refused" in vm.run("stop", "small") and vm.run("fenced", "small")["running"]


def test_prepare_switches_the_layout_once(vm):
    vm.run("drain", "small")
    vm.scratch, *vm.ram_sizes = SIZES["large"]
    vm.calls.clear()
    assert vm.run("prepare", "large") == {"storage": "ram"}
    assert vm.mode.read_text() == "ram 57 56\n"
    assert [args[1:] for args in vm.calls if args[0] == "systemctl"] == [
        ("stop", "ram.service"),
        ("start", "ram.service"),
        ("start", "docker.service"),
    ]
    vm.calls.clear()
    assert vm.run("prepare", "large") == {"storage": "ram"}
    assert not any(args[0] == "systemctl" for args in vm.calls), "a repeated prepare must not remount"
    vm.space["free"] -= 1
    with pytest.raises(module.Unsafe, match="insufficient"):
        vm.run("verify-storage", "large")


def test_status_is_ready_only_for_a_probe_of_this_container_now(vm):
    vm.run("drain", "small")
    vm.container["State"]["Running"] = True
    ready = vm.run("status", "small")
    assert ready["ready"] and ready["held"] and ready["running"] and ready["sequence"] == 8
    assert (ready["memory_bytes"], ready["scratch_bytes"]) == (6 * sc.GIB, 4 * sc.GIB)
    old = (vm.control / "probe.json").read_text()
    vm.answers = False  # A new boot or container: only the old answer is there, the journal is still ahead.
    assert vm.run("status", "small")["ready"] is False and (vm.control / "probe.json").read_text() == old
    assert vm.run("release", "small") == {"busy": "the worker is not ready"} and vm.hold.exists()
    vm.answers = "then-restart"
    assert vm.run("status", "small")["ready"] is False, "the container changed while it was asked"
    vm.answers, vm.capacity = True, ""
    assert vm.run("status", "small")["ready"] is False, "the worker does not report its capacity"
    vm.capacity = "small"
    assert vm.run("status", "large").get("ready") is not True
    vm.transition = "another"
    assert vm.run("status", "small")["ready"] is False
    vm.transition = ME
    assert vm.run("release", "small") == {"held": False} == vm.run("release", "small")
    assert not vm.hold.exists() and vm.run("status", "small")["held"] is False


@pytest.mark.parametrize(
    "line",
    [
        "/usr/bin/python3 /home/op/.ansible/tmp/ansible-tmp-5-6/AnsiballZ_docker_container.py",
        "sudo -H -S -n -u root /bin/sh -c echo BECOME-SUCCESS-abc ; /usr/bin/python3",
        "/bin/sh -c /usr/bin/python3 && sleep 0",
    ],
)
def test_remote_work_of_a_timed_out_run_must_end_first(vm, line):
    vm.run("drain", "small")
    vm.others = [line]
    for action in ("stop", "prepare", "cancel", "status", "release"):
        assert "Ansible task" in vm.run(action, "small")["busy"], action
    vm.others = ["/usr/bin/python3 /usr/bin/unattended-upgrade", "sshd: op"]
    assert vm.run("stop", "small") == fenced()


def test_one_helper_at_a_time(vm):
    entered, leave = threading.Event(), threading.Event()
    slow = VM(vm.root)
    slow.container = vm.container
    real = slow.remote_work
    slow.remote_work = lambda: entered.set() or leave.wait(10) and real()
    thread = threading.Thread(target=slow.run, args=("drain", "small"))
    thread.start()
    entered.wait(10)
    assert "earlier operation" in vm.run("cancel", "small")["busy"]
    leave.set()
    thread.join()
    assert vm.run("fenced", "small") == fenced(), "the first caller finished undisturbed"


def role(vm, action, token="", sizes=(0, 0, 0)):
    """The Kolla role's side: another process with its own arguments."""
    helper = VM(vm.root)
    helper.container, helper.transition = vm.container, token
    helper.scratch, *helper.ram_sizes = sizes
    return helper.run(action, "small")


def test_role_and_drain_exclude_each_other(vm):
    token = role(vm, "role-lock")["lock"]
    assert vm.run("drain", "small")["busy"] == "a Kolla run is working on the worker container"
    assert not vm.hold.exists() and vm.container["State"]["Running"], "the drain must not even place its hold"
    assert vm.run("cancel", "small") == {"held": False}, "giving up needs no lock"
    assert "another Kolla run" in role(vm, "role-lock")["refused"]
    assert role(vm, "role-unlock", "somebody else") == {"lock": None} and vm.role.exists()
    assert role(vm, "role-unlock", token) == {"lock": None} == role(vm, "role-unlock", token)
    assert vm.run("drain", "small") == fenced()
    assert "A resize holds this build worker: transition-1" in role(vm, "role-lock")["refused"]
    assert not vm.role.exists()


def test_role_lock_and_drain_are_decided_in_one_step(vm):
    """Whoever is inside the helper keeps the other one out until its marker is durable."""
    entered, leave = threading.Event(), threading.Event()
    slow = VM(vm.root)
    slow.container, slow.transition, slow.scratch = vm.container, "", 0
    real = slow.lock_role
    slow.lock_role = lambda mode: entered.set() or leave.wait(10) and real(mode)
    thread = threading.Thread(target=slow.run, args=("role-lock", "small"))
    thread.start()
    entered.wait(10)
    assert "earlier operation" in vm.run("drain", "small")["busy"]
    leave.set()
    thread.join()
    assert "Kolla run" in vm.run("drain", "small")["busy"] and not vm.hold.exists()


def test_role_lock_left_by_the_scalers_own_run_does_not_block_the_recovery(vm):
    vm.run("drain", "small")
    assert role(vm, "role-lock", ME) == {"lock": ME} == role(vm, "role-lock", ME)
    assert vm.run("prepare", "small") == {"storage": "disk"} and not vm.role.exists()
    vm.role.write_text("a manual override\n")
    for action in ("stop", "prepare", "cancel", "release"):
        assert vm.run(action, "small")["stale_role_lock"], action


def test_role_lock_needs_the_layout_and_journal_its_variables_describe(vm):
    assert "lock" in role(vm, "role-lock", sizes=SIZES["small"])
    vm.role.unlink()
    (vm.work / ".palimpsest-mode").write_text("ram\n")
    assert "mode mismatch" in role(vm, "role-lock", sizes=SIZES["small"])["refused"] and not vm.role.exists()
    vm.hold.write_text("maintenance\n")
    assert "lock" in role(vm, "role-lock"), "stopping needs no scratch, and a hold placed by hand is no obstacle"


def test_held_tells_whether_the_release_already_happened(vm):
    assert vm.run("held", "small") == {"held": False}
    vm.run("drain", "small")
    assert vm.run("held", "small") == {"held": True}
    vm.run("prepare", "small"), vm.start()
    assert vm.run("release", "small") == {"held": False} == vm.run("held", "small")
    vm.hold.write_text("maintenance\n")  # Placed by an operator after our release.
    assert vm.run("held", "small") == {"held": False} == vm.run("release", "small") and vm.hold.exists()


@pytest.mark.parametrize("damage", ["missing", "other-channel", "no-identity", "tmpfs"])
def test_storage_check_needs_the_exact_persistent_journal(vm, damage, monkeypatch):
    assert vm.run("verify-storage", "small")["sequence"] == 7
    if damage == "missing":
        vm.journal.unlink()
    elif damage == "other-channel":
        vm.journal.write_text(json.dumps({"phase": "idle", "channel": OTHER, "sequence": 7}))
    elif damage == "no-identity":
        (vm.control / "channel").unlink()
    else:
        real = vm.mount
        monkeypatch.setattr(vm, "mount", lambda p, c: real(p, c) | ({"fstype": "tmpfs"} if p == vm.control else {}))
    with pytest.raises((module.Unsafe, FileNotFoundError)):
        vm.run("verify-storage", "small")
    assert not vm.journal.exists() if damage == "missing" else True


@pytest.fixture
def legacy(vm):
    """Before the managed layout: the journal is in the unmanaged worker's directory."""
    path = vm.root / "legacy"
    path.mkdir()
    vm.journal.rename(path / "worker.json")
    vm.journal.with_name("worker.lock").unlink()
    vm.journal.parent.rmdir()
    for name in ("channel", "gate.lock"):
        (vm.control / name).unlink()
    vm.container["State"]["Running"] = False
    return path


def test_offline_journal_handoff_there_and_back(vm, legacy):
    assert vm.run("import-journal", str(legacy))["sequence"] == 7
    assert vm.run("import-journal", str(legacy))["sequence"] == 7, "repeating it is harmless"
    assert [path.name for path in legacy.iterdir()] == [module.MOVED], "a legacy worker halts on this file"
    assert vm.journal.stat().st_mode & 0o777 == (vm.control / "gate.lock").stat().st_mode & 0o777 == 0o600
    vm.journal.write_text(json.dumps({"phase": "idle", "channel": CHANNEL, "sequence": 20}))
    assert "newer" in vm.run("import-journal", str(legacy))["refused"], "never go back to an old sequence"
    exported = vm.run("export-journal", str(legacy))
    assert exported == {"journal": str(legacy / "worker.json")} == vm.run("export-journal", str(legacy))
    assert json.loads((legacy / "worker.json").read_text())["sequence"] == 20
    assert [path.name for path in legacy.iterdir()] == ["worker.json"] and not vm.journal.exists()
    with pytest.raises(FileNotFoundError):
        vm.run("verify-storage", "small")
    assert vm.run("import-journal", str(legacy))["sequence"] == 20


@pytest.mark.parametrize("at", ["target", "rename"])
def test_interrupted_handoff_can_be_repeated(vm, legacy, at, monkeypatch):
    name = "atomic" if at == "target" else "sync_directory"
    real = getattr(module, name)
    monkeypatch.setattr(module, name, lambda *a: real(*a) or (_ for _ in ()).throw(KeyboardInterrupt))
    with pytest.raises(KeyboardInterrupt):
        vm.run("import-journal", str(legacy))
    monkeypatch.setattr(module, name, real)
    assert vm.run("import-journal", str(legacy))["sequence"] == 7
    assert (vm.control / "channel").read_text() == CHANNEL + "\n" and not (legacy / "worker.json").exists()


@pytest.mark.parametrize("problem", ["running", "locked", "held", "busy-journal", "other-target", "nothing"])
def test_handoff_refuses_anything_uncertain(vm, legacy, problem):
    source, context = legacy / "worker.json", None
    if problem == "running":
        vm.container["State"]["Running"] = True
    elif problem == "locked":
        (legacy / "worker.lock").touch()
        context = Locked(legacy / "worker.lock", fcntl.LOCK_EX)
    elif problem == "held":
        vm.hold.write_text("x")
    elif problem == "busy-journal":
        source.write_text(json.dumps({"phase": "claimed", "channel": CHANNEL, "sequence": 7}))
    elif problem == "other-target":
        vm.journal.parent.mkdir()
        vm.journal.write_text(json.dumps({"phase": "idle", "channel": OTHER, "sequence": 1}))
    else:
        source.unlink()
    before = source.read_text() if source.exists() else None
    if context:
        context.__enter__()
    assert "refused" in vm.run("import-journal", str(legacy))
    if context:
        context.__exit__()
    assert (source.read_text() if source.exists() else None) == before


def test_role_lock_from_earlier_boot_is_not_removed_even_by_its_owner(vm, monkeypatch):
    boot = "boot-one"
    monkeypatch.setattr(vm, "boot_id", lambda: boot, raising=False)
    vm.run("drain", "small")
    assert vm.run("role-lock", "small") == {"lock": ME}
    saved = json.loads(vm.role.read_text())
    assert saved["boot_id"] == boot and saved["created_at"] > 0
    boot = "boot-two"
    for action in ("role-status", "prepare", "configure-check", "role-lock", "role-unlock"):
        result = vm.run(action, "small")
        assert result.get("stale_role_lock") is True or "role.lock" in result["refused"]
    assert json.loads(vm.role.read_text()) == saved and vm.hold.exists()


@pytest.mark.parametrize(
    "hold,running,absent", [("maintenance\n", True, False), (None, False, False), (None, False, True)]
)
def test_health_reports_any_hold_and_container_state_without_writing(vm, hold, running, absent):
    if hold:
        vm.hold.write_text(hold)
    vm.container["State"]["Running"] = running
    if absent:
        vm.container = None
    before = vm.journal.read_bytes()
    assert vm.run("health", "small") == {"held": bool(hold), "running": running}
    assert vm.journal.read_bytes() == before
    assert (vm.hold.read_text() if vm.hold.exists() else None) == hold


@pytest.mark.parametrize("when", ["before", "after"])
def test_interrupted_role_lock_keeps_the_claim_journal_and_fence(vm, monkeypatch, when):
    vm.run("drain", "small")
    hold, journal = vm.hold.read_bytes(), vm.journal.read_bytes()
    real = module.atomic

    def interrupt(path, data):
        if path != vm.role or when == "after":
            real(path, data)
        if path == vm.role:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(module, "atomic", interrupt)
        with pytest.raises(KeyboardInterrupt):
            vm.run("role-lock", "small")
    monkeypatch.setattr(vm, "boot_id", lambda: "new-boot")
    if when == "after":
        assert vm.run("status", "small")["stale_role_lock"]
        assert vm.run("cancel", "small")["stale_role_lock"]
    assert vm.hold.read_bytes() == hold and vm.journal.read_bytes() == journal
    assert not vm.container["State"]["Running"]


def test_cancel_keeps_hold_if_container_exits_immediately_after_start(vm, monkeypatch):
    vm.run("drain", "small")
    start = vm.start

    def start_and_exit():
        assert start()
        vm.container["State"]["Running"] = False
        return True

    monkeypatch.setattr(vm, "start", start_and_exit)
    journal = vm.journal.read_bytes()
    assert "not running" in vm.run("cancel", "small")["blocked"]
    assert vm.hold.exists() and vm.journal.read_bytes() == journal
