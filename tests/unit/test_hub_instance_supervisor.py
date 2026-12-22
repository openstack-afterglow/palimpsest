"""The oci-root carrier's supervision loop with real child processes, run as an ordinary process.

This proves the loop's own logic (one sealed report, restart delays, session cleanup). It does not
prove behaviour as a real PID 1: orphan adoption, signals from the kernel, ACPI shutdown, power-off.
"""

import os
import signal
import sys
import time

import pytest

from palimpsest_local import hub_instance_supervisor as supervision

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process semantics")


class Client:
    def __init__(self):
        self.reports = []
        self.restarts = []
        self.on_report = lambda: None
        self.on_replay = lambda: None
        self.delivered = True
        self.replays = []
        self.on_restart = lambda: None

    def report(self, status, code=None, *, exit_code=None, stdout="", stderr=""):
        self.reports.append(
            {"status": status, "code": code, "exit_code": exit_code, "stdout": stdout, "stderr": stderr}
        )
        self.on_report()
        return self.delivered

    def replay(self):
        self.replays.append(time.time())
        self.on_replay()
        return self.delivered

    def report_restart(self, restarts, last_exit_code, state):
        self.restarts.append((restarts, last_exit_code, state, time.time()))
        self.on_restart()


@pytest.fixture
def handlers():
    saved = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


def make(tmp_path, command, *, readiness=(), restart=False, resuming=False, undelivered=False, ttl=30.0, **settings):
    client = Client()
    events = []
    spec = {
        "instance_id": "12345678-1234-4234-8234-123456789abc",
        "command": ["/bin/sh", "-c", command],
        "readiness_argv": list(readiness),
        "expires_at": time.time() + ttl,
        **({"restart": {"policy": "unless-stopped", "capability": "r" * 40}} if restart else {}),
    }
    forwarded = {"stdout": bytearray(), "stderr": bytearray()}
    value = supervision.Supervisor(
        spec,
        client=client,
        env={"PATH": "/usr/bin:/bin", "MARK": str(tmp_path)},
        cwd=str(tmp_path),
        resuming=resuming,
        undelivered=undelivered,
        retain=lambda: events.append("retain"),
        console=lambda event, **fields: events.append(event),
        sink=lambda channel, data: forwarded[channel].extend(data),
        reap_all=False,
    )
    value.tick = 0.02
    value.probe_interval = 0.05
    value.drain_seconds = 0.3
    value.term_grace = 1.0
    for name, item in settings.items():
        setattr(value, name, item)
    value.events, value.forwarded = events, forwarded
    # Requested waits are recorded instead of measured: the assertions do not depend on host load.
    value.idles = []
    idle = value._idle

    def recorded(seconds):
        value.idles.append(seconds)
        idle(seconds)

    value._idle = recorded
    return value, client


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def wait_gone(pid, seconds=3.0):
    until = time.time() + seconds
    while time.time() < until:
        if gone(pid):
            return True
        time.sleep(0.02)
    return False


def test_one_shot_success_is_retained_then_reported_once_with_its_output(tmp_path, handlers):
    value, client = make(tmp_path, 'echo "out in $PWD"; echo err >&2; echo "$MARK" > env.txt')
    assert value.run() == "idle"
    assert client.reports == [
        {"status": "ready", "code": None, "exit_code": 0, "stdout": f"out in {tmp_path}\n", "stderr": "err\n"}
    ]
    assert value.events.index("retain") < value.events.index("result")
    assert (tmp_path / "env.txt").read_text().strip() == str(tmp_path)
    assert bytes(value.forwarded["stdout"]).startswith(b"out in ") and client.restarts == []


def test_one_shot_failure_reports_command_failed_and_retains_nothing(tmp_path, handlers):
    value, client = make(tmp_path, "echo before; exit 3")
    assert value.run() == "idle"
    assert client.reports == [
        {"status": "error", "code": "command_failed", "exit_code": 3, "stdout": "before\n", "stderr": ""}
    ]
    assert "retain" not in value.events


def test_a_command_that_cannot_be_executed_is_a_bounded_failure_not_a_hang(tmp_path, handlers):
    value, client = make(tmp_path, "unused")
    value.spec["command"] = ["/nonexistent/binary"]
    assert value.run() == "idle"
    assert (client.reports[0]["status"], client.reports[0]["code"], client.reports[0]["exit_code"]) == (
        "error",
        "command_failed",
        127,
    )


def test_only_the_first_bytes_are_kept_for_the_report_while_everything_reaches_the_console(tmp_path, handlers):
    value, client = make(tmp_path, "head -c 20000 /dev/zero | tr '\\0' x")
    assert value.run() == "idle"
    assert len(client.reports[0]["stdout"]) == supervision.MAX_CAPTURE
    assert len(value.forwarded["stdout"]) == 20000


def test_one_shot_past_the_bootstrap_deadline_is_stopped_and_reported(tmp_path, handlers):
    value, client = make(tmp_path, "sleep 30", ttl=0.3)
    assert value.run() == "idle"
    assert client.reports[0]["status"] == "error" and client.reports[0]["code"] == "guest_execution_failed"
    assert wait_gone(value.main)


def test_readiness_probe_seals_ready_while_the_service_keeps_running_until_shutdown(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "sleep 0.2; touch ready; (sleep 30 &) ; echo started; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
    )
    client.on_report = lambda: os.kill(os.getpid(), signal.SIGTERM)  # A stop request once ready.
    assert value.run() == "shutdown"
    assert len(client.reports) == 1
    assert (client.reports[0]["status"], client.reports[0]["code"], client.reports[0]["exit_code"]) == (
        "ready",
        None,
        None,
    )
    assert value.events.index("retain") < value.events.index("result") < value.events.index("shutdown")
    assert wait_gone(value.main)


def test_shutdown_kills_the_whole_session_of_the_command(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "sleep 60 & echo $! > child.pid; touch ready; wait",
        readiness=["/bin/sh", "-c", "test -e ready"],
    )
    client.on_report = value.request_stop
    assert value.run() == "shutdown"
    assert wait_gone(int((tmp_path / "child.pid").read_text()))


def test_a_child_is_in_its_own_session_before_spawn_returns_and_is_killed_directly_without_a_group(
    tmp_path, handlers, monkeypatch
):
    """Review P2-1: a stop must not miss a child that has not created its group yet."""
    value, _ = make(tmp_path, "exec sleep 30")
    pid = value._spawn(["/bin/sh", "-c", "exec sleep 30"], capture=False)
    assert os.getpgid(pid) == pid and os.getsid(pid) == pid  # Already true when _spawn returns.
    value.main = pid

    def no_group(target, number):
        raise ProcessLookupError

    monkeypatch.setattr(os, "killpg", no_group)
    value._stop_main()
    assert not value._alive(pid) and wait_gone(pid)


def test_a_child_that_cannot_be_killed_does_not_block_the_stop_forever(tmp_path, handlers):
    value, _ = make(tmp_path, "exec sleep 30", term_grace=0.1, kill_grace=0.2)
    value.main = value._spawn(["/bin/sh", "-c", "exec sleep 30"], capture=False)
    value._kill_group = lambda pid, number: None  # Signals have no effect.
    started = time.time()
    value._stop_main()
    assert time.time() - started < 5 and "stop-unsettled" in value.events
    os.kill(value.main, signal.SIGKILL)
    os.waitpid(value.main, 0)


def test_a_service_that_exits_before_it_is_ready_is_an_error(tmp_path, handlers):
    value, client = make(tmp_path, "echo bye >&2; exit 4", readiness=["/bin/sh", "-c", "exit 1"])
    assert value.run() == "idle"
    assert client.reports == [
        {"status": "error", "code": "guest_execution_failed", "exit_code": 4, "stdout": "", "stderr": "bye\n"}
    ]
    assert "retain" not in value.events


def test_a_probe_that_succeeds_after_the_workload_exited_is_not_ready(tmp_path, handlers):
    """Review P1-4: the probe can pass on what a dead workload left behind."""
    value, client = make(tmp_path, "touch ready; exit 0", readiness=["/bin/sh", "-c", "sleep 0.3; test -e ready"])
    assert value.run() == "idle"
    assert [(r["status"], r["code"], r["exit_code"]) for r in client.reports] == [
        ("error", "guest_execution_failed", 0)
    ]
    assert "retain" not in value.events


def test_a_probe_that_succeeds_after_the_bootstrap_deadline_is_not_ready(tmp_path, handlers):
    value, client = make(tmp_path, "exec sleep 30", readiness=["/bin/sh", "-c", "sleep 0.6"], ttl=0.3)
    assert value.run() == "idle"
    assert [(r["status"], r["code"]) for r in client.reports] == [("error", "guest_execution_failed")]
    assert "retain" not in value.events and wait_gone(value.main)


def test_a_stop_request_during_a_passing_probe_reports_nothing(tmp_path, handlers):
    value, client = make(tmp_path, "exec sleep 30", readiness=["/bin/sh", "-c", "exit 0"])
    probe = value._probe

    def stopped_meanwhile(deadline):
        result = probe(deadline)
        value.request_stop()
        return result

    value._probe = stopped_meanwhile
    assert value.run() == "shutdown"
    assert client.reports == [] and "retain" not in value.events and wait_gone(value.main)


def test_a_probe_that_hangs_is_killed_and_counts_as_not_ready(tmp_path, handlers):
    value, client = make(tmp_path, "sleep 30", readiness=["/bin/sh", "-c", "sleep 30"], ttl=0.6, probe_timeout=0.1)
    started = time.time()
    assert value.run() == "idle"
    assert client.reports[0]["code"] == "guest_execution_failed" and time.time() - started < 10
    assert wait_gone(value.main)


def test_unless_stopped_restarts_with_doubling_delays_and_reports_each_step(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "echo run >> runs; touch ready; sleep 0.4; exit 7",
        readiness=["/bin/sh", "-c", "test -e ready"],
        restart=True,
        restart_base=0.1,
        restart_cap=0.2,
    )

    def stop_after_three():
        if len([item for item in client.restarts if item[2] == "running"]) == 3:
            value.request_stop()

    client.on_restart = stop_after_three
    assert value.run() == "shutdown"
    assert [item[:3] for item in client.restarts] == [
        (1, 7, "backoff"),
        (1, 7, "running"),
        (2, 7, "backoff"),
        (2, 7, "running"),
        (3, 7, "backoff"),
        (3, 7, "running"),
    ]
    backoffs = [seconds for seconds in value.idles if seconds > value.probe_interval]
    assert len(backoffs) == 3
    assert 0.05 < backoffs[0] <= 0.1 and 0.15 < backoffs[1] <= 0.2 and 0.15 < backoffs[2] <= 0.2  # 0.1, 0.2, cap
    assert (tmp_path / "runs").read_text().count("run") == 4
    assert len(client.reports) == 1 and client.reports[0]["status"] == "ready"  # The result stays sealed.


def test_delay_resets_after_a_long_enough_run(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "touch ready; sleep 0.3; exit 1",
        readiness=["/bin/sh", "-c", "test -e ready"],
        restart=True,
        restart_base=0.05,
        restart_cap=5.0,
        restart_reset=0.2,
        probe_interval=0.011,
    )
    client.on_restart = lambda: len(client.restarts) == 6 and value.request_stop()
    assert value.run() == "shutdown"
    backoffs = [seconds for seconds in value.idles if seconds > value.probe_interval]
    # Never 0.05, 0.1, 0.2: each run outlived the reset time, so every wait is the base delay.
    assert len(backoffs) == 3 and all(seconds <= 0.05 for seconds in backoffs)


def test_without_the_policy_an_exited_service_is_not_restarted(tmp_path, handlers):
    value, client = make(tmp_path, "touch ready; sleep 0.3; exit 0", readiness=["/bin/sh", "-c", "test -e ready"])
    assert value.run() == "idle"
    assert client.restarts == [] and "command-exited" in value.events and len(client.reports) == 1


def test_a_rebooted_instance_serves_again_without_a_second_result(tmp_path, handlers):
    value, client = make(
        tmp_path, "echo run >> runs; sleep 0.05; exit 9", restart=True, resuming=True, restart_base=0.05
    )
    client.on_restart = lambda: len(client.restarts) == 2 and value.request_stop()
    assert value.run() == "shutdown"
    assert client.reports == [] and "retain" not in value.events
    assert [item[:3] for item in client.restarts] == [(1, 9, "backoff"), (1, 9, "running")]


def test_an_unacknowledged_ready_result_is_replayed_while_serving_until_the_hub_takes_it(tmp_path, handlers):
    """Review P1-5: three quick attempts are not the end of the first result."""
    value, client = make(
        tmp_path, "touch ready; exec sleep 30", readiness=["/bin/sh", "-c", "test -e ready"], redeliver_base=0.05
    )
    client.delivered = False

    def accepted_on_the_third():
        if len(client.replays) == 3:
            client.delivered = True
            value.request_stop()

    client.on_replay = accepted_on_the_third
    assert value.run() == "shutdown"
    assert len(client.reports) == 1 and len(client.replays) >= 3 and value.undelivered is False
    gaps = [b - a for a, b in zip(client.replays, client.replays[1:], strict=False)]
    assert gaps[1] > gaps[0] * 1.2  # The delay doubles.


def test_a_ready_result_that_is_never_acknowledged_stops_the_workload_at_the_expiry(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        redeliver_base=0.05,
        ttl=1.0,
    )
    client.delivered = False
    with pytest.raises(ValueError, match="^result_undelivered$"):
        value.run()
    assert client.replays and wait_gone(value.main)


def test_a_reboot_with_a_pending_ready_result_serves_and_replays_without_deciding_again(tmp_path, handlers):
    value, client = make(tmp_path, "exec sleep 30", resuming=True, undelivered=True, redeliver_base=0.05)
    client.on_replay = value.request_stop
    assert value.run() == "shutdown"
    assert client.reports == [] and len(client.replays) == 1 and value.undelivered is False


def event(kind, key, value):
    return supervision.INPUT_EVENT.pack(0, 0, kind, key, value)


def test_the_acpi_power_button_is_found_by_name_and_only_a_power_key_press_counts(tmp_path):
    for name, label in (("event0", "Power Button"), ("event1", "AT Translated Set 2 keyboard"), ("mouse0", "x")):
        (tmp_path / "sys" / name / "device").mkdir(parents=True)
        (tmp_path / "sys" / name / "device/name").write_text(label + "\n")
    (tmp_path / "dev").mkdir()
    (tmp_path / "dev/event0").write_bytes(b"")
    (tmp_path / "dev/event1").write_bytes(b"")
    opened = supervision.power_buttons(str(tmp_path / "sys"), str(tmp_path / "dev"))
    assert len(opened) == 1 and os.readlink(f"/dev/fd/{opened[0]}") if sys.platform == "linux" else len(opened) == 1
    os.close(opened[0])
    assert supervision.power_buttons(str(tmp_path / "missing")) == []
    assert supervision.power_pressed(event(1, 116, 1)) is True
    assert supervision.power_pressed(event(0, 0, 0) + event(1, 116, 1)) is True
    assert supervision.power_pressed(event(1, 116, 0)) is False  # Release.
    assert supervision.power_pressed(event(1, 30, 1)) is False  # Another key.
    assert supervision.power_pressed(event(1, 116, 1)[:-1]) is False  # A short read.


def test_a_power_button_press_stops_the_service_like_a_stop_signal(tmp_path, handlers):
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    value, client = make(tmp_path, "touch ready; exec sleep 30", readiness=["/bin/sh", "-c", "test -e ready"])
    value.selector.register(reader, supervision.selectors.EVENT_READ, supervision.POWER)
    client.on_report = lambda: os.write(writer, event(4, 4, 1) + event(1, 116, 1) + event(0, 0, 0))
    assert value.run() == "shutdown"
    assert "power-button" in value.events and value.events.index("power-button") < value.events.index("shutdown")
    assert wait_gone(value.main)
    os.close(writer)


def test_a_one_shot_command_still_ends_idle_while_the_power_button_is_watched(tmp_path, handlers):
    reader, writer = os.pipe()
    value, client = make(tmp_path, "echo done")
    value.selector.register(reader, supervision.selectors.EVENT_READ, supervision.POWER)
    started = time.time()
    assert value.run() == "idle" and client.reports[0]["stdout"] == "done\n"
    assert time.time() - started < 5  # The watched descriptor is not mistaken for command output.
    os.close(writer)


def test_only_a_real_pid_1_signals_every_process_at_shutdown(tmp_path, handlers, monkeypatch):
    value, _ = make(tmp_path, "true")
    value.reap_all = True
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, number: killed.append((pid, number)))
    value._terminate_everything()
    assert killed == []  # This test process is not PID 1.


@pytest.mark.parametrize(
    ("user", "expected"),
    [
        ("", (0, 0)),
        ("0", (0, 0)),
        ("1000", (1000, 1000)),  # Matched numeric uid takes the account's primary group.
        ("4242", (4242, 0)),  # Unmatched numeric uid keeps gid 0.
        ("app", (1000, 1000)),
        ("app:staff", (1000, 50)),
        ("app:77", (1000, 77)),
        ("4242:staff", (4242, 50)),
    ],
)
def test_runtime_user_resolves_like_the_oci_chroot_runner(user, expected):
    passwd = "root:x:0:0:root:/root:/bin/sh\napp:x:1000:1000::/home/app:/bin/sh\n"
    group = "root:x:0:\nstaff:x:50:app\n"
    assert supervision.runtime_identity(user, passwd, group) == expected


@pytest.mark.parametrize("user", ["nobody-here", "app:nogroup", str(2**32), "app:" + str(2**32)])
def test_unresolvable_runtime_user_is_refused(user):
    passwd = "app:x:1000:1000::/home/app:/bin/sh\n"
    with pytest.raises(ValueError, match="invalid_runtime_identity"):
        supervision.runtime_identity(user, passwd, "staff:x:50:\n")
    with pytest.raises(ValueError):
        supervision.runtime_identity("app", None, None)


def test_environment_and_exit_codes_follow_the_runner():
    assert supervision.environment({"env": ["PATH=/opt/bin", "A=b=c"]}) == {"PATH": "/opt/bin", "HOME": "/", "A": "b=c"}
    assert supervision.environment({})["PATH"] == supervision.DEFAULT_PATH
    assert supervision.exit_code(3 << 8) == 3 and supervision.exit_code(signal.SIGKILL) == -9
