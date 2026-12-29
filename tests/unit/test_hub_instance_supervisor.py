"""The oci-root carrier's supervision loop with real child processes, run as an ordinary process.

This proves the loop's own logic (one sealed report, restart delays, session cleanup). It does not
prove behaviour as a real PID 1: orphan adoption, signals from the kernel, ACPI shutdown, power-off.
"""

import errno
import os
import select
import signal
import stat
import sys
import time
from contextlib import closing, suppress
from types import SimpleNamespace

import pytest

from palimpsest_local import hub_instance_supervisor as supervision

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process semantics")


class Client:
    """The Hub client as the loop uses it: `seal` in the loop, `send` and `report_restart` offloaded."""

    def __init__(self):
        self.reports = []
        self.restarts = []
        self.sends = []
        self.settled = 0
        self.on_report = lambda: None
        self.on_replay = lambda: None
        self.delivered = True
        self.refusal = supervision.UNANSWERED  # What `send` returns while `delivered` is False.
        self.on_restart = lambda: None

    def seal(self, status, code=None, *, exit_code=None, stdout="", stderr=""):
        self.reports.append(
            {"status": status, "code": code, "exit_code": exit_code, "stdout": stdout, "stderr": stderr}
        )
        return b"sealed body"

    def send(self, body, attempts=1):
        self.sends.append((time.time(), body))
        (self.on_report if self.reports and len(self.sends) == 1 else self.on_replay)()
        return supervision.ACKNOWLEDGED if self.delivered else self.refusal

    def settle(self):
        self.settled += 1

    def pending(self):
        return b"pending body"

    @property
    def replays(self):
        """Send times after this boot's own first attempt."""
        return [at for at, _ in self.sends[1 if self.reports else 0 :]]

    def report_restart(self, restarts, last_exit_code, state):
        self.restarts.append((restarts, last_exit_code, state, time.time()))
        self.on_restart()


@pytest.fixture
def handlers():
    saved = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


def make(
    tmp_path,
    command,
    *,
    readiness=(),
    restart=False,
    resuming=False,
    undelivered=False,
    unsettled=False,
    ttl=30.0,
    client=None,
    power=(),
    **settings,
):
    """`client=None`: the loop's decisions, with Hub calls run in the loop so that hooks see them."""
    inline = client is None
    client = client or Client()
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
        **({"unsettled": True} if unsettled else {}),
        retain=lambda: events.append("retain"),
        console=lambda event, **fields: events.append(event),
        sink=lambda channel, data: forwarded[channel].extend(data),
        reap_all=False,
        power=power,
        inline_calls=inline,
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
            # "running" is reported right after the spawn: let the command write its line before it is stopped.
            until = time.monotonic() + 10
            while (tmp_path / "runs").read_text().count("run") < 4 and time.monotonic() < until:
                time.sleep(0.01)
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


def test_a_ready_result_that_the_hub_refuses_after_the_expiry_stops_the_workload(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        redeliver_base=0.05,
        redeliver_cap=0.1,
        ttl=1.0,
        refusals_final=4,
        refusal_span=0.6,
    )
    client.delivered, client.refusal = False, supervision.REFUSED
    started = time.time()
    with pytest.raises(ValueError, match="^result_undelivered$"):
        value.run()
    # Refusals before the expiry were retried and do not count. After it, review R7: not the first
    # refusal but the fourth in a row or later, and not before they span 0.6 s.
    assert time.time() - started >= 1.5 and wait_gone(value.main)
    late = [at for at, _ in client.sends if at >= value.spec["expires_at"]]
    assert len(late) >= 4 and late[-1] - late[0] >= 0.5 and len(client.sends) > len(late)
    assert value.events.count("result-refused") == 1 and value.events[-1] == "command-stopped"


def test_one_refusal_after_the_expiry_does_not_stop_a_healthy_workload(tmp_path, handlers):
    """Review R7: a single 404 or 403 from a proxy in front of the Hub was taken for the Hub's verdict."""
    value, client = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        redeliver_base=0.05,
        redeliver_cap=0.1,
        ttl=0.5,
        refusals_final=3,
        refusal_span=0.0,
    )
    # After the expiry: refused twice, no answer (the count starts again), refused twice, acknowledged.
    answers = [supervision.REFUSED] * 2 + [supervision.UNANSWERED] + [supervision.REFUSED] * 2
    main, late = [], []

    def after_the_expiry():
        if time.time() < value.spec["expires_at"]:
            client.refusal = supervision.UNANSWERED
            return
        main.append(value.main)
        late.append(answers[len(late)] if len(late) < len(answers) else supervision.ACKNOWLEDGED)
        client.delivered, client.refusal = late[-1] == supervision.ACKNOWLEDGED, late[-1]
        if client.delivered:
            value.request_stop()

    client.delivered = False
    client.on_report = client.on_replay = after_the_expiry
    assert value.run() == "shutdown"  # Used to raise result_undelivered at the first refusal.
    assert late == answers + [supervision.ACKNOWLEDGED] and client.settled == 1 and value.undelivered is False
    assert len(set(main)) == 1 and value.restarts == 0  # The same command through all of it.
    assert value.events.count("result-refused") == 2  # Once per run of refusals.
    # Enough refusals in too short a time are not final either: the span is required as well.
    value, client = make(
        tmp_path,
        "exec sleep 30",
        readiness=["/bin/sh", "-c", "exit 0"],
        resuming=True,
        undelivered=True,
        redeliver_base=0.02,
        redeliver_cap=0.02,
        ttl=-1.0,
        refusals_final=2,
        refusal_span=3600.0,
    )
    client.delivered, client.refusal = False, supervision.REFUSED
    client.on_replay = lambda: len(client.sends) >= 8 and value.request_stop()
    assert value.run() == "shutdown" and value._refusals >= 8 and value.undelivered is True


def test_a_stored_result_whose_reply_was_lost_is_acknowledged_after_the_expiry_and_the_workload_keeps_running(
    tmp_path, handlers
):
    """Review N6: without an answer nothing is known; the expiry alone must not stop a ready workload."""
    value, client = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        redeliver_base=0.05,
        redeliver_cap=0.2,
        ttl=0.6,
    )
    client.delivered = False  # The Hub stored the result; no reply reaches the guest.
    main = []

    def answered_well_after_the_expiry():
        main.append(value.main)
        if time.time() >= value.spec["expires_at"] + 0.6:
            client.delivered = True  # The identical replay is acknowledged although the capability expired.
            value.request_stop()

    client.on_replay = answered_well_after_the_expiry
    assert value.run() == "shutdown"
    assert value.undelivered is False and client.settled == 1
    assert len({body for _, body in client.sends}) == 1  # Always the same bytes.
    # The same command was alive through every attempt after the expiry: never stopped, never restarted.
    assert len(set(main)) == 1 and value.restarts == 0 and "result" in value.events


def test_an_error_result_is_not_sent_again_after_the_expiry(tmp_path, handlers):
    value, client = make(tmp_path, "exit 3", redeliver_base=0.05, ttl=0.5)
    client.delivered = False
    assert value.run() == "idle"
    time.sleep(0.6)
    value._redeliver()  # The attempt in flight at the expiry is the last one.
    sent = len(client.sends)
    value._redeliver_at = 0.0
    value._redeliver()
    assert value.undelivered is False and len(client.sends) == sent and client.settled == 0


def test_a_reboot_with_a_pending_ready_result_serves_and_replays_without_deciding_again(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "exec sleep 30",
        readiness=["/bin/sh", "-c", "exit 0"],  # A service: without a probe it would be a finished one-shot.
        resuming=True,
        undelivered=True,
        redeliver_base=0.05,
    )
    client.on_replay = value.request_stop
    assert value.run() == "shutdown"
    assert client.reports == [] and len(client.replays) == 1 and value.undelivered is False
    assert client.sends[0][1] == b"pending body" and client.settled == 1  # The recorded bytes, then the ledger.


# --- a Hub that does not answer (review N5) -------------------------------------------------------


class SilentHub:
    """A client whose network calls really block, as in a child process they do no harm.

    Calls run in forked children, so what they did is read back from files, not from this object.
    """

    def __init__(self, directory, *, block=("send", "restart"), answer_after=None):
        self.directory, self.block, self.answer_after = directory, block, answer_after
        self.reports = []
        self.settled = 0

    def seal(self, status, code=None, *, exit_code=None, stdout="", stderr=""):
        self.reports.append(status)
        return b"sealed body"

    def _called(self, kind):
        with open(self.directory / (kind + ".calls"), "a") as stream:
            stream.write(f"{os.getpid()}\n")
        return len((self.directory / (kind + ".calls")).read_text().split())

    def send(self, body, attempts=1):
        count = self._called("send")
        if self.answer_after is not None and count > self.answer_after:
            return True
        if "send" in self.block:
            time.sleep(120)
        return False

    def settle(self):
        self.settled += 1

    def pending(self):
        return b"pending body"

    def report_restart(self, restarts, last_exit_code, state):
        self._called("restart")
        if "restart" in self.block:
            time.sleep(120)

    def pids(self, kind):
        path = self.directory / (kind + ".calls")
        return [int(item) for item in path.read_text().split()] if path.exists() else []


def press_after(seconds):
    """A stand-in power button: one key press arrives on its descriptor after `seconds`."""
    import subprocess

    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    script = "import os, sys, time; time.sleep(float(sys.argv[1])); os.write(1, bytes.fromhex(sys.argv[2]))"
    presser = subprocess.Popen([sys.executable, "-c", script, str(seconds), event(1, 116, 1).hex()], stdout=writer)
    os.close(writer)
    return reader, presser


def test_a_hub_that_never_answers_does_not_delay_the_power_button_output_reaping_or_restarts(tmp_path, handlers):
    """A blocked result report used to stop the loop for 30 s and more; a blocked restart report too."""
    client = SilentHub(tmp_path)
    reader, presser = press_after(2.0)
    value, _ = make(
        tmp_path,
        "echo run >> runs; touch ready; (sleep 0.2; echo orphaned) & echo before-exit; sleep 0.4; exit 7",
        readiness=["/bin/sh", "-c", "test -e ready"],
        restart=True,
        client=client,
        power=[reader],
        restart_base=0.1,
        restart_cap=0.2,
        call_deadline=60.0,
    )
    started = time.time()
    assert value.run() == "shutdown"
    took = time.time() - started
    presser.wait(10)
    # The button was pressed at 2 s and handled at once, although every Hub call was still blocked.
    assert 2.0 <= took < 8.0, took
    assert client.reports == ["ready"] and client.settled == 0 and value.undelivered is True
    # Meanwhile the command exited and was restarted several times, and its output kept arriving.
    assert (tmp_path / "runs").read_text().count("run") >= 3 and value.restarts >= 2
    assert bytes(value.forwarded["stdout"]).count(b"before-exit") >= 3
    # One blocked result delivery and one blocked restart report at a time, never a pile of them.
    assert len(client.pids("send")) == 1 and len(client.pids("restart")) == 1
    # Shutdown killed and reaped the blocked calls: no zombie and no survivor.
    for pid in client.pids("send") + client.pids("restart"):
        assert pid not in value.live and wait_gone(pid)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
    assert "power-button" in value.events and value.events.index("power-button") < value.events.index("shutdown")


def test_a_hub_call_is_killed_at_its_total_deadline_and_the_result_is_delivered_by_a_later_attempt(tmp_path, handlers):
    client = SilentHub(tmp_path, answer_after=2)  # Two attempts hang; the third is acknowledged.
    value, _ = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        client=client,
        call_deadline=0.3,
        redeliver_base=0.05,
    )
    console = value.console

    def stop_once_delivered(name, **fields):
        console(name, **fields)
        value.lines.append((name, fields))
        if name == "result" and fields.get("delivered") == 1:
            value.request_stop()

    value.lines = []
    value.console = stop_once_delivered
    started = time.time()
    assert value.run() == "shutdown"
    assert time.time() - started < 10
    results = [fields for name, fields in value.lines if name == "result"]
    assert results == [
        {"status": "ready", "code": "-", "delivered": 0},
        {"status": "ready", "code": "-", "delivered": 1, "replayed": 1},
    ]
    assert [fields for name, fields in value.lines if name == "hub-call"] == [{"timeout": 1, "seconds": 0}] * 2
    assert client.settled == 1 and value.undelivered is False  # The ledger is written by the loop itself.
    pids = client.pids("send")
    assert len(pids) == 3 and len(set(pids)) == 3 and os.getpid() not in pids  # Each attempt was a child.
    for pid in pids:
        assert pid not in value.live and wait_gone(pid)
    assert not value.statuses or set(value.statuses) == {value.main}  # No status of a call is left over.


def test_restart_status_is_sent_one_at_a_time_and_only_the_newest_waits(tmp_path, handlers):
    client = Client()
    value, _ = make(tmp_path, "exec sleep 30")
    value.client = client
    held = []
    value._offload = lambda call: held.append(call) or {"pid": None, "outcome": None}  # It stays in flight.
    value._restart_report(1, 7, "backoff")
    value._restart_report(1, 7, "running")
    value._restart_report(2, 7, "backoff")
    assert len(held) == 1 and value._restart_next == (2, 7, "backoff")  # "running" of round 1 was superseded.
    value._restart_call["outcome"] = supervision.ACKNOWLEDGED
    value._restart_tick()
    assert len(held) == 2 and value._restart_next is None
    for call in held:
        call()
    assert [item[:3] for item in client.restarts] == [(1, 7, "backoff"), (2, 7, "backoff")]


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
    value.spec["stop_signal"] = 2  # Linux SIGINT, also 2 on the supported test hosts.
    value.selector.register(reader, supervision.selectors.EVENT_READ, supervision.POWER)
    client.on_report = lambda: os.write(writer, event(4, 4, 1) + event(1, 116, 1) + event(0, 0, 0))
    assert value.run() == "shutdown"
    assert "power-button" in value.events and value.events.index("power-button") < value.events.index("shutdown")
    assert os.WTERMSIG(value.statuses[value.main]) == signal.SIGINT
    assert wait_gone(value.main)
    os.close(writer)


@pytest.mark.parametrize("declared", [None, 2, 3, 28])
def test_stop_signals_the_workload_then_escalates_to_its_group_on_the_same_deadline(tmp_path, monkeypatch, declared):
    value, _ = make(tmp_path, "true")
    if declared is not None:
        value.spec["stop_signal"] = declared
    value.main = 42
    value.live.add(value.main)
    now = 0.0
    sent = []

    def step(timeout):
        nonlocal now
        now += timeout

    def kill_group(pid, number):
        sent.append(("group", pid, number, now))
        if number == signal.SIGKILL:
            value.live.discard(pid)

    monkeypatch.setattr(value, "clock", SimpleNamespace(time=lambda: now))
    monkeypatch.setattr(value, "_step", step)
    monkeypatch.setattr(value, "_kill_group", kill_group)
    monkeypatch.setattr(os, "kill", lambda pid, number: sent.append(("leader", pid, number, now)))
    value._stop_main()
    first, last = sent
    assert first == (("group", 42, signal.SIGTERM, 0.0) if declared is None else ("leader", 42, declared, 0.0))
    assert last[:3] == ("group", 42, signal.SIGKILL)
    assert value.term_grace == 1.0 and supervision.Supervisor.term_grace == 10.0
    assert value.term_grace <= last[3] < value.term_grace + 0.051


# A leader and a child in its group that note which of them got the signal. The leader stays long
# enough after its own signal for the child to have noted one too.
PAIR = """
(trap 'echo child >> got; exit 0' HUP TERM; echo $(exec sh -c 'echo $PPID') > child
 while :; do sleep 0.05; done) &
trap 'echo leader >> got; sleep 0.5; exit 7' HUP TERM
while ! test -s child; do sleep 0.02; done; touch ready
while :; do sleep 0.05; done
"""


@pytest.mark.parametrize(
    ("declared", "told"),
    [(None, ["child", "leader"]), (signal.SIGHUP, ["leader"]), (signal.SIGTERM, ["leader"])],
)
def test_a_declared_stop_signal_reaches_the_leader_only_and_the_default_reaches_its_group(
    tmp_path, handlers, declared, told
):
    value, client = make(tmp_path, PAIR, readiness=["/bin/sh", "-c", "test -e ready"], term_grace=10.0)
    if declared is not None:
        value.spec["stop_signal"] = int(declared)
    client.on_report = value.request_stop
    try:
        assert value.run() == "shutdown"
        assert sorted((tmp_path / "got").read_text().split()) == told
        assert supervision.exit_code(value.statuses[value.main]) == 7  # It ended by itself, not by SIGKILL.
        if hasattr(os, "waitid"):  # Without it (macOS) nothing is signalled once the leader was collected.
            assert wait_gone(int((tmp_path / "child").read_text()))
    finally:
        with suppress(OSError):
            os.killpg(value.main, signal.SIGKILL)


def test_a_leader_that_ignores_its_declared_signal_is_killed_with_its_group_after_the_grace(tmp_path, handlers):
    command = "trap '' HUP; sleep 30 & echo $! > child; touch ready; wait"
    value, client = make(tmp_path, command, readiness=["/bin/sh", "-c", "test -e ready"], term_grace=0.3)
    value.spec["stop_signal"] = int(signal.SIGHUP)
    client.on_report = value.request_stop
    assert value.run() == "shutdown"
    assert os.WTERMSIG(value.statuses[value.main]) == signal.SIGKILL
    assert wait_gone(int((tmp_path / "child").read_text()))


def test_a_declared_stop_signal_is_never_sent_to_a_collected_leader(tmp_path, monkeypatch):
    value, _ = make(tmp_path, "true")
    value.spec["stop_signal"] = int(signal.SIGHUP)
    value.main = value._spawn(["/bin/sh", "-c", "exit 0"], capture=True)
    while value._alive(value.main):
        value._step(0.02)

    def refused(*args):
        raise AssertionError("the pid may belong to another process now")

    monkeypatch.setattr(os, "kill", refused)
    monkeypatch.setattr(os, "killpg", refused)
    value._stop_main()


def test_non_workload_shutdown_still_starts_with_sigterm(monkeypatch):
    sent = []
    monkeypatch.setattr(os, "getpid", lambda: 1)
    monkeypatch.setattr(os, "kill", lambda pid, number: sent.append((pid, number)))

    def no_children(pid, flags):
        raise ChildProcessError

    monkeypatch.setattr(os, "waitpid", no_children)
    supervision.terminate_everything(lambda *args, **kwargs: None)
    assert sent == [(-1, signal.SIGTERM)]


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


# --- workload output (review N7) ------------------------------------------------------------------


def test_workload_output_is_kept_in_a_bounded_rotating_file(tmp_path):
    path = tmp_path / "log/workload.log"
    log = supervision.WorkloadLog(str(path), limit=1000)
    for number in range(40):
        log("stdout" if number % 2 else "stderr", (b"%02d" % number) * 50)  # 100 bytes each, 4000 in all.
    current, rotated = path.read_bytes(), (tmp_path / "log/workload.log.1").read_bytes()
    assert (
        len(current) <= 1000
        and len(rotated) <= 1000
        and sorted(os.listdir(tmp_path / "log"))
        == [
            "workload.log",
            "workload.log.1",
        ]
    )
    # The newest output is kept, in order, across the rotation; the oldest is gone.
    assert (rotated + current).endswith(b"38" * 50 + b"39" * 50) and b"00" * 50 not in rotated + current
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    log(b"stdout", b"x" * 5000)  # One chunk larger than the bound keeps its tail.
    assert path.read_bytes() == b"x" * 1000
    log.close()
    log.close()
    # A reboot appends to what is there and counts it against the bound.
    again = supervision.WorkloadLog(str(path), limit=1000)
    again("stdout", b"y")
    assert (
        again.size == 1 and path.read_bytes() == b"y" and (tmp_path / "log/workload.log.1").read_bytes() == b"x" * 1000
    )
    again.close()


def test_the_workload_log_is_never_written_through_a_link_or_to_something_that_is_not_a_file(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("keep")
    (tmp_path / "log").mkdir()
    (tmp_path / "log/workload.log").symlink_to(outside)
    log = supervision.WorkloadLog(str(tmp_path / "log/workload.log"))
    with pytest.raises(OSError):
        log("stdout", b"secret")
    assert outside.read_text() == "keep"
    (tmp_path / "log/workload.log").unlink()
    os.mkfifo(tmp_path / "log/workload.log")
    with pytest.raises(OSError):
        log("stdout", b"secret")  # Opening a FIFO for writing without a reader must not block PID 1.


def test_a_log_that_cannot_be_written_is_reported_once_and_does_not_disturb_the_workload(tmp_path, handlers):
    value, client = make(tmp_path, "for n in 1 2 3 4 5; do echo line $n; sleep 0.05; done")

    def broken(channel, data):
        raise OSError(28, "No space left on device")

    value.sink = broken
    assert value.run() == "idle"
    assert client.reports[0]["status"] == "ready" and client.reports[0]["stdout"].count("line") == 5
    assert value.events.count("workload-log") == 1


def test_the_carrier_sends_workload_output_to_the_state_partition_and_only_its_own_lines_to_the_console(
    tmp_path, handlers, monkeypatch
):
    """Nothing the workload prints reaches the console: only `console(...)` events do."""
    lines = []
    opened = []
    real_open = os.open

    def recording_open(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(supervision, "power_buttons", lambda: [])
    monkeypatch.setattr(os, "open", recording_open)
    log = tmp_path / "state/log/workload.log"
    marker = "token-printed-by-the-workload"
    runtime = SimpleNamespace(
        spec={
            "instance_id": "12345678-1234-4234-8234-123456789abc",
            "command": [
                "/bin/sh",
                "-c",
                f"echo {marker}; echo {marker}-err >&2; head -c 300000 /dev/zero | tr '\\0' z",
            ],
            "readiness_argv": [],
            "expires_at": time.time() + 30,
            "runtime": {"env": [], "working_dir": str(tmp_path), "user": str(os.getuid())},
        },
        client=Client(),
        result_settled=False,
        undelivered=False,
    )
    value = supervision.Supervisor.for_runtime(
        runtime, console=lambda event, **fields: lines.append((event, fields)), log=str(log)
    )
    value.identity, value.reap_all, value.inline_calls = None, False, True
    assert value.run() == "idle"
    value.sink.close()
    written = log.read_bytes()
    assert written.count(marker.encode()) == 2 and written.count(b"z") == 300000
    assert ("workload-log", {"path": str(log), "bytes": supervision.LOG_BYTES, "rotated": 1}) in lines
    assert marker not in repr(lines) and "/dev/console" not in opened
    assert isinstance(value.sink, supervision.WorkloadLog) and supervision.LOG_BYTES == 16 * 1024**2


def test_shutdown_closes_the_log_so_that_the_state_partition_can_be_remounted_read_only(tmp_path, handlers):
    value, client = make(tmp_path, "echo up; touch ready; exec sleep 30", readiness=["/bin/sh", "-c", "test -e ready"])
    value.sink = supervision.WorkloadLog(str(tmp_path / "log/workload.log"))
    client.on_report = value.request_stop
    assert value.run() == "shutdown"
    assert value.sink.fd is None and (tmp_path / "log/workload.log").read_bytes() == b"up\n"


# --- smaller findings of the review (P3) ----------------------------------------------------------


def test_a_one_shot_command_that_completed_is_not_run_again_on_a_reboot_without_a_restart_policy(tmp_path, handlers):
    value, client = make(tmp_path, "echo run >> runs", resuming=True)
    assert value.run() == "idle"
    assert not (tmp_path / "runs").exists() and value.main is None and client.reports == []
    assert "command-skipped" in value.events and "command-start" not in value.events
    # A pending result of that command is still delivered.
    value, client = make(tmp_path, "echo run >> runs", resuming=True, undelivered=True)
    assert value.run() == "idle"
    assert not (tmp_path / "runs").exists() and len(client.sends) == 1 and value.undelivered is False
    # The restart policy says run it again; a service with a readiness probe always starts again.
    value, client = make(tmp_path, "echo run >> runs; sleep 0.05", resuming=True, restart=True, restart_base=0.05)
    client.on_restart = value.request_stop
    assert value.run() == "shutdown" and (tmp_path / "runs").read_text().count("run") == 1
    value, client = make(
        tmp_path, "echo service >> runs; exec sleep 30", resuming=True, readiness=["/bin/sh", "-c", "exit 0"]
    )
    value.tick = 0.3
    stop = value._serve

    def serve_briefly():
        value.request_stop()
        stop()

    value._serve = serve_briefly
    assert value.run() == "shutdown" and "command-start" in value.events and wait_gone(value.main)


def test_a_held_pid_1_still_powers_off_when_the_power_button_is_pressed(tmp_path, handlers):
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    lines, done = [], []

    def off():
        done.append("off")
        raise OSError(1, "power-off returned")

    os.write(writer, event(1, 28, 1) + event(1, 116, 0))  # Another key, and a power-key release: nothing.
    supervision.hold(
        console=lambda name, **fields: lines.append((name, fields)),
        quiesce=lambda: done.append("quiesce"),
        off=off,
        buttons=lambda: [reader],
        reap=False,
        turns=1,
    )
    assert done == [] and lines == []
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    os.write(writer, event(1, 116, 1))
    started = time.time()
    supervision.hold(
        console=lambda name, **fields: lines.append((name, fields)),
        quiesce=lambda: done.append("quiesce"),
        off=off,
        buttons=lambda: [reader],
        reap=False,
        turns=2,
    )
    # The disk is closed before the power-off; a power-off that fails is held, not exited.
    assert done == ["quiesce", "off"] and time.time() - started < 5
    assert lines == [
        ("power-button", {"pressed": 1, "held": 1}),
        ("failed", {"stage": "power_off", "code": "power_off_failed"}),
    ]
    os.close(writer)


def test_the_log_is_closed_when_supervision_ends_with_a_failure(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        redeliver_base=0.05,
        ttl=0.3,
        refusals_final=1,
        refusal_span=0.0,
    )
    value.sink = supervision.WorkloadLog(str(tmp_path / "log/workload.log"))
    value.sink("stdout", b"x")
    client.delivered, client.refusal = False, supervision.REFUSED
    with pytest.raises(ValueError, match="^result_undelivered$"):
        value.run()
    assert value.sink.fd is None


# --- a state partition that cannot be written when the Hub acknowledges (review R1) --------------


def full_disk(client, failures):
    """`settle` fails like a full state partition for the first `failures` calls."""
    calls = []

    def settle():
        calls.append(time.time())
        if len(calls) <= failures:
            raise OSError(errno.ENOSPC, "No space left on device")
        client.settled += 1

    client.settle = settle
    return calls


def test_a_full_state_partition_when_the_hub_acknowledges_does_not_end_supervision(tmp_path, handlers):
    value, client = make(
        tmp_path,
        "touch ready; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -e ready"],
        redeliver_base=0.05,
        settle_base=0.05,
        settle_cap=0.2,
    )
    calls = full_disk(client, 3)
    console, lines = value.console, []

    def watch(name, **fields):
        console(name, **fields)
        lines.append((name, fields))
        if (name, fields) == ("result-state", {"recorded": 1}):
            value.request_stop()

    value.console = watch
    main = []
    client.on_report = lambda: main.append(value.main)
    assert value.run() == "shutdown"  # Used to raise OSError out of the loop: PID 1 went to hold.
    # The Hub was asked once: its acknowledgement was kept in memory, only the local write was repeated.
    assert len(client.sends) == 1 and client.settled == 1 and len(calls) == 4
    assert value.undelivered is False and value._unsettled is False
    gaps = [b - a for a, b in zip(calls, calls[1:], strict=False)]
    assert gaps[0] >= 0.04 and gaps[2] > gaps[0] * 1.2  # A doubling delay, not a busy loop.
    results = [(name, fields) for name, fields in lines if name.startswith("result")]
    assert results == [
        ("result-state", {"recorded": 0, "error": "OSError"}),  # Once, not once per attempt.
        ("result", {"status": "ready", "code": "-", "delivered": 1}),
        ("result-state", {"recorded": 1}),
    ]
    assert main == [value.main] and value.restarts == 0  # The same command all along.


def test_an_acknowledgement_that_a_full_disk_kept_out_of_the_ledger_at_boot_is_written_while_serving(
    tmp_path, handlers
):
    value, client = make(
        tmp_path,
        "exec sleep 30",
        readiness=["/bin/sh", "-c", "exit 0"],
        resuming=True,
        unsettled=True,
        settle_base=0.05,
    )
    calls = full_disk(client, 2)
    console = value.console
    value.console = lambda name, **fields: (console(name, **fields), fields.get("recorded") and value.request_stop())
    assert value.run() == "shutdown"
    assert len(calls) == 3 and client.settled == 1 and client.sends == [] and client.reports == []
    # Still full at shutdown: one more attempt, and the stop is not disturbed by its failure.
    value, client = make(
        tmp_path, "exec sleep 30", readiness=["/bin/sh", "-c", "exit 0"], resuming=True, unsettled=True
    )
    calls = full_disk(client, 10**6)
    value.settle_base = 60.0
    value.console = lambda name, **fields: name == "result-state" and value.request_stop()
    assert value.run() == "shutdown" and len(calls) == 2 and value._unsettled is True


@pytest.mark.parametrize("error", [RuntimeError("loop defect"), MemoryError(), OSError(errno.EIO, "I/O error")])
def test_supervision_that_ends_with_an_exception_leaves_no_workload_behind(tmp_path, handlers, error):
    """Review R1: PID 1 holds afterwards, and a held PID 1 neither reads output nor restarts."""
    value, client = make(
        tmp_path,
        "touch ready; (exec sleep 31) & echo $! > child; exec sleep 30",
        readiness=["/bin/sh", "-c", "test -s child && test -e ready"],
    )

    def broken():
        raise error

    value._serve = broken
    with pytest.raises(type(error)):
        value.run()
    child = int((tmp_path / "child").read_text())
    assert wait_gone(value.main) and wait_gone(child)  # The command and its session.
    assert value.main not in value.live and not value._outputs()
    assert value.events[-1] == "command-stopped"
    # Also when the orderly stop itself fails: the direct SIGKILL does not need the loop.
    value, client = make(tmp_path, "exec sleep 30", readiness=["/bin/sh", "-c", "exit 0"])
    value._serve = broken
    value._step = lambda timeout=None: (_ for _ in ()).throw(RuntimeError("the loop is broken too"))
    step = supervision.Supervisor._step
    probes = []

    def until_ready(timeout=None):
        if "result" in value.events:
            raise RuntimeError("the loop is broken too")
        probes.append(1)
        step(value, timeout)

    value._step = until_ready
    with pytest.raises(type(error)):
        value.run()
    assert probes and wait_gone(value.main)


# --- the power button before the supervision loop exists (review R3) ------------------------------


def test_a_wait_of_the_boot_sequence_ends_at_once_when_the_power_key_is_pressed(monkeypatch):
    # Read real pipe events, but advance a controlled clock instead of racing a delayed writer
    # and a 0.35 s elapsed-time ceiling on a loaded host.
    now, waits = 0.0, []

    def sleep(seconds):
        nonlocal now
        now += seconds

    def select_now(readers, writers, errors, timeout):
        waits.append(timeout)
        ready = select.select(readers, writers, errors, 0)
        if not ready[0]:
            sleep(timeout + 1)  # A descheduled caller may return well after its timeout.
        return ready

    monkeypatch.setattr(supervision, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(supervision, "select", SimpleNamespace(select=select_now))
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    opened = []
    watch = supervision.PowerWatch(buttons=lambda: opened.append(1) or [reader])
    try:
        assert watch.wait(0.1) is False and waits == [0.1]
        os.write(writer, event(1, 116, 1))
        started = now
        assert watch.wait(30.0) is True and now == started and waits[-1] == 30.0
        assert opened == [1]  # Opened once and kept.
        # Other keys and the end of a device are not a press; without a device the wait is a sleep.
        os.write(writer, event(1, 30, 1))
        assert watch.wait(0.1) is False
        assert watch.release() == [reader] and watch.descriptors == []
    finally:
        os.close(writer)
        os.close(reader)
    other, writer = os.pipe()
    os.close(writer)
    quiet = supervision.PowerWatch(buttons=lambda: [other])
    assert quiet.wait(0.1) is False and quiet.descriptors == []
    none = supervision.PowerWatch(buttons=lambda: [])
    started = now
    assert none.wait(0.1) is False and now == started + 0.1


def test_the_supervisor_takes_over_the_power_devices_the_boot_sequence_listened_on(tmp_path, monkeypatch, handlers):
    reader, writer = os.pipe()
    os.set_blocking(reader, False)
    watch = supervision.PowerWatch(buttons=lambda: [reader])
    assert watch.wait(0.01) is False
    os.write(writer, event(1, 116, 1))  # Pressed after the last boot wait, before the loop started.
    monkeypatch.setattr(supervision, "power_buttons", lambda: pytest.fail("the devices were opened a second time"))
    runtime = SimpleNamespace(
        spec={
            "instance_id": "12345678-1234-4234-8234-123456789abc",
            "command": ["/bin/sh", "-c", "exec sleep 30"],
            "readiness_argv": ["/bin/sh", "-c", "exit 0"],
            "expires_at": time.time() + 30,
            "runtime": {"env": [], "working_dir": str(tmp_path), "user": str(os.getuid())},
        },
        client=Client(),
        result_settled=True,
        undelivered=False,
        watch=watch,
    )
    lines = []
    value = supervision.Supervisor.for_runtime(
        runtime, console=lambda name, **fields: lines.append((name, fields)), log=str(tmp_path / "log/workload.log")
    )
    value.identity, value.reap_all, value.inline_calls = None, False, True
    assert watch.descriptors == [] and ("power-button", {"sources": 1}) in lines
    assert value.run() == "shutdown" and ("power-button", {"pressed": 1}) in lines
    os.close(writer)


# --- Hub calls of PID 1 outside the supervision loop (review R5) ----------------------------------


def test_a_call_outside_the_loop_runs_in_a_child_with_a_total_deadline_and_is_collected(tmp_path):
    for outcome in supervision.OUTCOMES:
        assert supervision.call_bounded(lambda outcome=outcome: outcome, seconds=10) == outcome
    assert supervision.call_bounded(lambda: True, seconds=10) == supervision.ACKNOWLEDGED
    assert supervision.call_bounded(lambda: 1 / 0, seconds=10) == supervision.UNANSWERED
    assert supervision.call_bounded(lambda: os._exit(77), seconds=10) == supervision.UNANSWERED

    def silent():
        (tmp_path / "pid").write_text(str(os.getpid()))
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        time.sleep(120)
        return supervision.ACKNOWLEDGED

    lines = []
    started = time.time()
    outcome = supervision.call_bounded(silent, seconds=0.5, console=lambda name, **fields: lines.append((name, fields)))
    assert outcome == supervision.UNANSWERED and 0.5 <= time.time() - started < 5.0
    assert lines == [("hub-call", {"timeout": 1, "seconds": 0})]
    pid = int((tmp_path / "pid").read_text())
    assert pid != os.getpid() and wait_gone(pid)
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)  # Collected: no zombie is left to a PID 1 that may never reap again.


# --- no process for a Hub call (review R6) --------------------------------------------------------


def test_a_hub_call_that_cannot_be_forked_is_an_unanswered_attempt_not_the_end_of_supervision(
    tmp_path, handlers, monkeypatch
):
    client = SilentHub(tmp_path, block=(), answer_after=0)  # Every call that is made is acknowledged.
    value, _ = make(
        tmp_path,
        "touch ready; echo run >> runs; sleep 0.3; exit 7",
        readiness=["/bin/sh", "-c", "test -e ready"],
        restart=True,
        client=client,
        redeliver_base=0.1,
        restart_base=0.05,
        restart_cap=0.1,
    )
    fork, failed = supervision.fork_call, []

    def scarce(call, *, alarm):
        if len(failed) < 6:
            failed.append(time.time())
            raise OSError(errno.EAGAIN, "Resource temporarily unavailable")
        return fork(call, alarm=alarm)

    monkeypatch.setattr(supervision, "fork_call", scarce)
    console, lines = value.console, []

    def watch(name, **fields):
        console(name, **fields)
        lines.append((name, fields))
        if name == "result" and fields.get("delivered") == 1:
            value.request_stop()

    value.console = watch
    assert value.run() == "shutdown"  # Used to raise OSError out of the loop: PID 1 went to hold.
    assert len(failed) == 6 and value.undelivered is False and client.settled == 1
    assert [fields for name, fields in lines if name == "hub-call"] == [{"started": 0}]  # Once per shortage.
    assert [fields for name, fields in lines if name == "result"] == [
        {"status": "ready", "code": "-", "delivered": 0},
        {"status": "ready", "code": "-", "delivered": 1, "replayed": 1},
    ]
    # Meanwhile the command was restarted: the loop went on, and dropped restart reports did not stop it.
    assert value.restarts >= 1 and (tmp_path / "runs").read_text().count("run") >= 2
    assert len(client.pids("send")) == 1


def test_the_supervisor_tells_the_client_how_each_hub_call_ended(tmp_path, handlers):
    """Review S3: calls run in children; only the loop can count the ones that got no answer."""
    value, client = make(
        tmp_path, "touch ready; exec sleep 30", readiness=["/bin/sh", "-c", "test -e ready"], redeliver_base=0.05
    )
    told = []
    client.observe = told.append
    client.delivered = False
    client.on_replay = lambda: setattr(client, "delivered", len(client.sends) >= 3)
    value.console = lambda name, **fields: (
        value.events.append(name),
        name == "result" and fields.get("delivered") == 1 and value.request_stop(),
    )
    assert value.run() == "shutdown" and told == ["unanswered", "unanswered", "acknowledged"]
    # A restart report that nothing answered is not repeated, and is counted.
    value, client = make(tmp_path, "exit 3", restart=True, resuming=True, restart_base=0.05)
    told = []
    client.observe = lambda outcome: (told.append(outcome), len(told) >= 2 and value.request_stop())
    client.report_restart = lambda *arguments: client.restarts.append(arguments) or False
    assert value.run() == "shutdown" and told[:2] == ["unanswered", "unanswered"]
    assert len(client.restarts) == len(told)


def test_abandoning_signals_no_process_group_whose_leader_was_already_collected(tmp_path, handlers, monkeypatch):
    """Review S4: after the orderly stop had reaped the command, its number was signalled once more
    as a process group. A pid that was collected can be given to any new process."""

    def broken():
        raise RuntimeError("loop defect")

    def abandoned(prepare):
        value, _ = make(tmp_path, "exec sleep 30", readiness=["/bin/sh", "-c", "exit 0"])
        value._serve = broken
        signals, state = [], {"watch": False}
        killpg, kill = os.killpg, os.kill

        def spy(real, name):
            def call(pid, number):
                if state["watch"]:
                    signals.append((name, pid, pid in value.live))
                return real(pid, number)

            return call

        monkeypatch.setattr(supervision.os, "killpg", spy(killpg, "killpg"))
        monkeypatch.setattr(supervision.os, "kill", spy(kill, "kill"))
        prepare(value, state)
        with pytest.raises(RuntimeError):
            value.run()
        monkeypatch.setattr(supervision.os, "killpg", killpg)
        monkeypatch.setattr(supervision.os, "kill", kill)
        assert wait_gone(value.main) and value.main not in value.live and value.events[-1] == "command-stopped"
        return value, signals

    # The orderly stop finished: nothing is signalled after it.
    def after_the_stop(value, state):
        stop = value._stop_main

        def stopped():
            stop()
            state["watch"] = True

        value._stop_main = stopped

    value, signals = abandoned(after_the_stop)
    assert signals == []

    # The orderly stop broke off after it had collected the command: the number is not ours any more.
    def breaks_after_reaping(value, state):
        stop = value._stop_main

        def stopped():
            stop()
            state["watch"] = True
            raise RuntimeError("closing the outputs failed")

        value._stop_main = stopped

    value, signals = abandoned(breaks_after_reaping)
    assert signals == []

    # It broke off before: the command is still an uncollected child and is killed directly.
    def breaks_at_once(value, state):
        def stopped():
            state["watch"] = True
            raise RuntimeError("the loop is broken too")

        value._stop_main = stopped

    value, signals = abandoned(breaks_at_once)
    assert signals == [("killpg", value.main, True), ("kill", value.main, True)]


@pytest.mark.parametrize("finish", ["stop", "exit", "restart"])
def test_command_group_is_killed_once_before_the_leader_is_collected(tmp_path, monkeypatch, finish):
    if not hasattr(os, "waitid"):

        def waitid(kind, pid, options):
            assert kind == os.P_PID and options == os.WEXITED | os.WNOHANG | os.WNOWAIT
            with closing(select.kqueue()) as queue:
                change = select.kevent(
                    pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD, fflags=select.KQ_NOTE_EXIT
                )
                try:
                    exited = queue.control([change], 1, 0)
                except ProcessLookupError:  # Already a zombie; nobody has collected this child.
                    exited = True
            return SimpleNamespace(si_pid=pid) if exited else None

        monkeypatch.setattr(os, "waitid", waitid, raising=False)

    command = "exec sleep 30" if finish == "stop" else "exit 0"
    value, _ = make(tmp_path, command)
    value.main = leader = value._spawn(value.spec["command"], capture=True)
    real_killpg = os.killpg
    signals = []

    def signal_group(pid, number):
        if pid == leader and number == signal.SIGKILL:
            # waitpid(..., 0) will still have a child to collect after this signal.
            signals.append(pid in value.live)
        return real_killpg(pid, number)

    monkeypatch.setattr(supervision.os, "killpg", signal_group)
    try:
        if finish != "stop":
            if finish == "restart":
                value.spec["restart"] = {"policy": "unless-stopped"}
                value._idle = lambda _: value.request_stop()
            value._serve()
        value._stop_main()
        value._stop_main()  # Shutdown may follow an exited command or a restart backoff.
        assert signals == [True]
        with pytest.raises(ChildProcessError):
            os.waitpid(leader, os.WNOHANG)
    finally:
        value.selector.close()
