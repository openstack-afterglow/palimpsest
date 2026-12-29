"""Workload supervision for the Hub `oci-root` carrier's PID 1. Exercised in local TCG, not on Nova.

After `hub_instance_root` switched the actual root, this loop starts the image's command as a
child in that root, runs the readiness probe, seals the one result report, applies the restart
policy and reaps every child until the instance is shut down. It mirrors the `oci-chroot` guest
runner (`instance_bootstrap.render_runner`) so that the same image and request behave alike in both
modes: the same result bodies, the same restart delays (2 s doubling to 60 s, reset after 300 s of
uptime) and the same user and group resolution against the image's own account files.

Differences that follow from being PID 1 rather than a systemd service: there is no time bound
after readiness, orphans are reaped here, and a finished one-shot command leaves the VM running.
Workload output goes to a bounded rotating file on the state partition (`WorkloadLog`), not to
the console; the first bytes of it are still part of the result report, as in the runner.

Calls to the Hub never run in the loop: each is a child process with a total deadline, so a Hub
that stops answering cannot delay the power button, output, reaping or a restart. The boot
sequence and a failed boot use the same kind of child through `call_bounded`.

The loop is unit-tested with real child processes as an ordinary process. Signal delivery to a real
PID 1, ACPI shutdown and power-off are exercised by the local TCG harness only. Stdlib only.
"""

from __future__ import annotations

import os
import select
import selectors
import signal
import stat
import struct
import time

MAX_CAPTURE = 8192
# Workload output kept on the state partition: this much in the current file and as much in the
# one rotated file. Both fit in the margin the guest requires free before a first boot.
LOG_BYTES = 16 * 1024**2
POWER = "power"
# struct input_event on 64-bit Linux: two 64-bit time fields, type, code, value.
INPUT_EVENT = struct.Struct("<qqHHi")
EV_KEY, KEY_POWER = 1, 116


def power_pressed(data: bytes) -> bool:
    """Whether a read from an input event device contains a power-key press."""
    for offset in range(0, len(data) - INPUT_EVENT.size + 1, INPUT_EVENT.size):
        _, _, kind, code, value = INPUT_EVENT.unpack_from(data, offset)
        if kind == EV_KEY and code == KEY_POWER and value == 1:
            return True
    return False


def power_buttons(sysfs: str = "/sys/class/input", devices: str = "/dev/input") -> list[int]:
    """Open the ACPI power button's event devices.

    Nova's stop and soft reboot press the virtual power button. Without an init system nothing
    listens for it, so PID 1 reads the key itself.
    """
    found = []
    try:
        names = sorted(name for name in os.listdir(sysfs) if name.startswith("event"))
    except OSError:
        return found
    for name in names:
        try:
            with open(os.path.join(sysfs, name, "device/name"), encoding="ascii", errors="replace") as stream:
                label = stream.read(256).strip()
            if label != "Power Button":
                continue
            found.append(os.open(os.path.join(devices, name), os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC))
        except OSError:
            continue
    return found


class PowerWatch:
    """The power button while PID 1 is still booting and waits for the network.

    The boot sequence retries DHCP, metadata, the Hub's name and layers, on a reboot without a
    bound. A plain sleep there ignores Nova's stop until its timeout. `wait` sleeps the same
    time and returns True as soon as the power key is pressed. The devices are opened at the
    first wait that finds them (`/sys` and `/dev` exist only after the first boot stage) and
    are handed to the supervisor by `release`, so a press that is queued on them is not lost.
    """

    def __init__(self, *, buttons=power_buttons):
        self.buttons = buttons
        self.descriptors: list[int] = []

    def wait(self, seconds: float) -> bool:
        if not self.descriptors:
            self.descriptors = list(self.buttons())
        until = time.monotonic() + seconds
        while True:
            remaining = until - time.monotonic()
            if remaining <= 0:
                return False
            if not self.descriptors:
                time.sleep(remaining)
                return False
            try:
                readable = select.select(self.descriptors, [], [], remaining)[0]
            except (OSError, ValueError):
                readable = list(self.descriptors)  # A descriptor went bad: find it by reading.
            for descriptor in readable:
                try:
                    chunk = os.read(descriptor, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    self.descriptors.remove(descriptor)
                    try:
                        os.close(descriptor)
                    except OSError:
                        pass
                elif power_pressed(chunk):
                    return True

    def release(self) -> list[int]:
        found, self.descriptors = self.descriptors, []
        return found


DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
# Outcomes of a Hub call, as `hub_instance_root.HubClient.send` returns them. The position is the
# exit status of the child process that made the call.
ACKNOWLEDGED, UNANSWERED, REFUSED = "acknowledged", "unanswered", "refused"
OUTCOMES = (ACKNOWLEDGED, UNANSWERED, REFUSED)


def outcome_of(value) -> str:
    """A call's return value as an outcome: one of `OUTCOMES`, or truthy for acknowledged."""
    if value in OUTCOMES:
        return value
    return ACKNOWLEDGED if value and not isinstance(value, str) else UNANSWERED


def fork_call(call, *, alarm: int) -> int:
    """Run `call` in a forked child and return its pid. Raises OSError when there is no process.

    The child only talks to the network. Its exit status is the position of the call's outcome
    in `OUTCOMES` (see `status_outcome`); anything that goes wrong in it is `UNANSWERED`.
    """
    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            for name in ("SIGTERM", "SIGINT", "SIGPWR"):
                if hasattr(signal, name):
                    signal.signal(getattr(signal, name), signal.SIG_DFL)
            # Should the parent be unable to kill it: the default action of SIGALRM ends it.
            signal.alarm(alarm)
            status = OUTCOMES.index(outcome_of(call()))
        except BaseException:
            status = 1
        os._exit(status)
    return pid


def status_outcome(status: int) -> str:
    code = os.WEXITSTATUS(status) if os.WIFEXITED(status) else 1
    return OUTCOMES[code] if code < len(OUTCOMES) else UNANSWERED


def call_bounded(call, *, seconds: float = 30.0, console=lambda event, **fields: None, reap: float = 10.0) -> str:
    """One Hub call with a total deadline, for PID 1 while it is not in the supervision loop.

    The boot sequence replays a pending result, and a failed boot reports its error, before or
    without a supervisor. Socket timeouts bound single operations only: a Hub that accepts the
    connection and trickles or never answers would keep PID 1 there for minutes. The call runs
    in the same kind of child as the supervisor's (`fork_call`); this waits for it, kills it at
    `seconds` and collects it. No answer in time, and no process to ask with, is `UNANSWERED`.
    """
    try:
        pid = fork_call(call, alarm=int(seconds) + 5)
    except OSError:
        return UNANSWERED
    until, killed = time.monotonic() + seconds, False
    while True:
        try:
            done, status = os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            return UNANSWERED
        if done == pid:
            return UNANSWERED if killed else status_outcome(status)
        if time.monotonic() >= until:
            if killed:
                return UNANSWERED  # Not collected in time; whoever reaps next takes it.
            killed, until = True, time.monotonic() + reap
            console("hub-call", timeout=1, seconds=int(seconds))
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        time.sleep(0.02)


def read_text(path: str, *, limit: int = 1024 * 1024, follow: bool = True) -> str | None:
    """A bounded read of a file that the image or the user controls, or None.

    PID 1 reads `/etc/passwd`, `/etc/group`, `/etc/shells` and root's `authorized_keys` from the
    composed root. An image can put anything at those names. A FIFO would block a plain open
    forever and a device could be read without end, so the open does not block and only a regular
    file is read, up to `limit` bytes. A symbolic link is followed inside the composed root
    unless `follow` is false.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC | (0 if follow else os.O_NOFOLLOW))
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        chunks, remaining = [], limit
        while remaining > 0:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def runtime_identity(user: str, passwd: str | None, group: str | None) -> tuple[int, int]:
    """Numeric uid and gid of an OCI `user`, resolved against the image only.

    Same rules as the `oci-chroot` runner: an unmatched numeric uid keeps gid 0 unless a group is
    given; a matched uid takes the account's primary group. Supplementary groups are dropped.
    """
    name, _, group_name = (user or "0").partition(":")
    match = None
    for line in (passwd or "").splitlines():
        entry = line.split(":")
        if (
            len(line) <= 8192
            and len(entry) >= 4
            and (entry[0] == name or (name.isdigit() and entry[2].isdigit() and int(entry[2]) == int(name)))
        ):
            match = entry
            break
    uid = int(name) if name.isdigit() else int(match[2]) if match and match[2].isdigit() else None
    gid = int(match[3]) if match and match[3].isdigit() else 0
    if group_name:
        if group_name.isdigit():
            gid = int(group_name)
        else:
            found = next(
                (
                    line.split(":")
                    for line in (group or "").splitlines()
                    if line.split(":", 1)[0] == group_name and len(line) <= 8192
                ),
                None,
            )
            gid = int(found[2]) if found and len(found) >= 3 and found[2].isdigit() else None
    if uid is None or gid is None or not 0 <= uid < 2**32 or not 0 <= gid < 2**32:
        raise ValueError("invalid_runtime_identity")
    return uid, gid


def environment(runtime: dict) -> dict[str, str]:
    result = {"PATH": DEFAULT_PATH, "HOME": "/"}
    for entry in runtime.get("env", []):
        key, value = entry.split("=", 1)
        result[key] = value
    return result


def exit_code(status: int) -> int:
    """A wait status as the Hub's bounded exit code; a signal is negative, as in the runner."""
    if os.WIFSIGNALED(status):
        return max(-255, -os.WTERMSIG(status))
    return min(255, os.WEXITSTATUS(status))


class WorkloadLog:
    """Workload output on the state partition: bounded, rotating, readable over SSH.

    Output of an image's command is not the carrier's to print: it is unbounded, and it can hold
    whatever the workload prints, while a Nova console log is readable by everyone who may see
    the server and keeps only its last part. So the bytes go to `path` instead, unchanged, with
    stdout and stderr in arrival order. When `path` would grow beyond `limit` it becomes
    `path.1`, replacing the previous one: at most `2 * limit` bytes are kept.

    Writing is best effort and never blocks the loop for long: a full or read-only partition
    raises OSError, which the supervisor counts and reports once on the console.
    """

    def __init__(self, path: str, limit: int = LOG_BYTES):
        self.path, self.limit = path, limit
        self.fd: int | None = None
        self.size = 0

    def _open(self) -> None:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
        fd = os.open(self.path, flags, 0o600)
        try:
            information = os.fstat(fd)
            if not stat.S_ISREG(information.st_mode):
                raise OSError("workload log is not a regular file")
        except OSError:
            os.close(fd)
            raise
        self.fd, self.size = fd, information.st_size

    def __call__(self, channel: str, data: bytes) -> None:
        data = data[-self.limit :]
        if self.fd is None:
            self._open()
        if self.size + len(data) > self.limit:
            self.close()
            os.replace(self.path, self.path + ".1")
            self._open()
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            self.size += written
            view = view[written:]

    def close(self) -> None:
        """Before the state partition is remounted read-only: no descriptor may stay open for writing."""
        if self.fd is not None:
            fd, self.fd = self.fd, None
            os.close(fd)


def power_off() -> None:  # pragma: no cover - only meaningful as PID 1 of a VM
    import ctypes

    os.sync()
    libc = ctypes.CDLL(None, use_errno=True)
    # A successful power-off does not return. PID 1 holds instead of exiting when this raises.
    libc.reboot(0x4321FEDC)
    raise OSError(ctypes.get_errno(), "power-off returned")


def terminate_everything(console, *, clock=time, term_grace: float = 10.0, kill_grace: float = 10.0) -> None:
    """PID 1 only, before power-off: SSH sessions, the server and orphans, so the disk can be closed."""
    if os.getpid() != 1:
        return
    for number, grace in ((signal.SIGTERM, term_grace), (signal.SIGKILL, kill_grace)):
        try:
            os.kill(-1, number)
        except ProcessLookupError:
            return
        until = clock.time() + grace
        while clock.time() < until:
            try:
                if os.waitpid(-1, os.WNOHANG)[0] == 0:
                    clock.sleep(0.05)
            except ChildProcessError:
                return
    console("stop-unsettled", phase="everything", pid=-1)


def hold(
    *, console, quiesce=lambda: None, off=None, buttons=power_buttons, reap: bool | None = None, turns=None
) -> None:
    """Where PID 1 stays after a failure: the VM and its disk are kept as evidence. Never returns.

    It reaps whatever still exits and it still obeys the power button, so that a Nova stop or
    soft reboot of a held instance does not wait for its timeout: everything is terminated, the
    disk is closed (`quiesce`) and the machine powers off. If that fails, it goes on holding.
    `turns` bounds the loop in tests; the carrier never sets it.
    """
    off = off if off is not None else power_off
    reap = os.getpid() == 1 if reap is None else reap
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT):
        try:
            signal.signal(number, lambda *_: None)
        except (OSError, ValueError):
            pass
    selector = selectors.DefaultSelector()
    try:
        for descriptor in buttons():
            selector.register(descriptor, selectors.EVENT_READ)
    except Exception:
        pass
    while turns is None or turns > 0:
        turns = None if turns is None else turns - 1
        pressed = False
        try:
            while reap and os.waitpid(-1, os.WNOHANG)[0]:
                pass
        except ChildProcessError:
            pass
        try:
            if not selector.get_map():
                time.sleep(1)
            for key, _ in selector.select(1) if selector.get_map() else ():
                try:
                    chunk = os.read(key.fd, 4096)
                except BlockingIOError:
                    continue
                except OSError:
                    chunk = b""
                if not chunk:
                    selector.unregister(key.fd)
                    os.close(key.fd)
                pressed = pressed or power_pressed(chunk)
            if pressed:
                console("power-button", pressed=1, held=1)
                terminate_everything(console)
                quiesce()
                off()
        except BaseException:
            try:
                console("failed", stage="power_off", code="power_off_failed")
            except BaseException:
                pass


class Supervisor:
    restart_base = 2.0
    restart_cap = 60.0
    restart_reset = 300.0
    probe_timeout = 10.0
    probe_interval = 1.0
    drain_seconds = 2.0
    redeliver_base = 2.0
    redeliver_cap = 60.0
    # After the expiry a refusal of the pending `ready` result is the Hub's verdict only when it
    # is repeated: this many refusals in a row, the first and the last at least this far apart.
    # A single 404 or 403 can come from a proxy in front of the Hub that is being restarted or
    # reconfigured, and stopping a healthy workload for it cannot be undone. Any other outcome
    # in between (no answer, a server error) starts the count again.
    refusals_final = 5
    refusal_span = 300.0
    # Recording the Hub's acknowledgement on a state partition that cannot be written now.
    settle_base = 2.0
    settle_cap = 60.0
    # Total time one Hub call may take, whatever the Hub does: connect, TLS, request and reply.
    call_deadline = 30.0
    term_grace = 10.0
    kill_grace = 10.0
    tick = 0.2

    def __init__(
        self,
        spec: dict,
        *,
        client,
        env: dict[str, str],
        cwd: str = "/",
        identity: tuple[int, int] | None = None,
        resuming: bool = False,
        undelivered: bool = False,
        unsettled: bool = False,
        retain=lambda: None,
        console=lambda event, **fields: None,
        sink=lambda channel, data: None,
        clock=time,
        reap_all: bool | None = None,
        power: tuple[int, ...] | list[int] = (),
        inline_calls: bool = False,
    ):
        self.spec = spec
        self.client = client
        self.env = env
        self.cwd = cwd
        self.identity = identity
        self.resuming = resuming
        self.retain = retain
        self.console = console
        self.sink = sink
        self.clock = clock
        # Only a real PID 1 inherits orphans; an ordinary process must not reap foreign children.
        self.reap_all = os.getpid() == 1 if reap_all is None else reap_all
        self.stopping = False
        self.selector = selectors.DefaultSelector()
        self.captures = {"stdout": bytearray(), "stderr": bytearray()}
        self.statuses: dict[int, int] = {}
        self.live: set[int] = set()
        self.main: int | None = None
        self._killed_groups: set[int] = set()
        self.restarts = 0
        # A ready result that the Hub has not acknowledged yet; replayed until the capability expires.
        self.undelivered = undelivered
        for descriptor in power:
            self.selector.register(descriptor, selectors.EVENT_READ, POWER)
        self._redeliver_at = 0.0
        self._redeliver_delay = 0.0
        self._refusals = 0  # Consecutive refusals after the expiry, and when the first one came.
        self._refused_since = 0.0
        # The Hub acknowledged the result in this boot, but the ledger on the state partition
        # could not be rewritten (full or read-only). Only that local write is repeated.
        self._unsettled = unsettled
        self._settle_at = 0.0
        self._settle_delay = 0.0
        self._settle_failed = False
        # Hub calls run in child processes (see `_offload`). `inline_calls` runs them in the loop
        # instead; it exists for tests of the loop's own decisions and is never set by the carrier.
        self.inline_calls = inline_calls
        self._sink_failed = False
        self._fork_failed = False
        self._body: bytes | None = None  # The sealed result of this boot; None: ask the ledger.
        self._result = ("ready", None)  # What `undelivered` refers to, for the console line.
        self._first_attempt = False  # The next delivery outcome is this boot's first.
        self._delivery: dict | None = None  # The result delivery in flight.
        self._restart_call: dict | None = None  # The restart-status report in flight.
        self._restart_next: tuple | None = None  # The newest restart-status not sent yet.

    @classmethod
    def for_runtime(cls, runtime, *, console, log: str):
        """The supervisor of a booted instance. `log` is the workload log on the state partition.

        The console is given to `console` only: PID 1's own bounded diagnostics. No workload byte
        is written to it.
        """

        spec = runtime.spec
        watch = getattr(runtime, "watch", None)
        # The devices the boot sequence already listened on, with whatever is queued on them.
        power = (watch.release() if watch is not None else []) or power_buttons()
        console("power-button", sources=len(power))
        console("workload-log", path=log, bytes=LOG_BYTES, rotated=1)
        return cls(
            spec,
            client=runtime.client,
            env=environment(spec["runtime"]),
            cwd=spec["runtime"].get("working_dir") or "/",
            identity=runtime_identity(
                spec["runtime"].get("user") or "0", read_text("/etc/passwd"), read_text("/etc/group")
            ),
            # `resuming` here means: the first result is already decided (see Runtime.identify).
            resuming=runtime.result_settled,
            undelivered=runtime.undelivered,
            unsettled=bool(getattr(runtime, "unsettled", False)),
            console=console,
            sink=WorkloadLog(log),
            power=power,
        )

    # --- processes ----------------------------------------------------------------------------

    def _spawn(self, argv: list[str], *, capture: bool) -> int:
        pipes = [os.pipe(), os.pipe()] if capture else []
        # The parent learns through this pipe that the child has its own session and group, so a
        # stop that follows immediately can signal the group.
        joined, joining = os.pipe()
        pid = os.fork()
        if pid == 0:
            try:
                os.setsid()
                os.write(joining, b"s")
                null = os.open(os.devnull, os.O_RDWR)
                os.dup2(null, 0)
                os.dup2(pipes[0][1] if capture else null, 1)
                os.dup2(pipes[1][1] if capture else null, 2)
                os.closerange(3, 4096)
                for number in (signal.SIGTERM, signal.SIGINT, signal.SIGPIPE, signal.SIGCHLD):
                    signal.signal(number, signal.SIG_DFL)
                if self.identity is not None:
                    if capture and self.identity[0] != 0:
                        # /dev/stdout is a link to /proc/self/fd/1: opening it is a new open of
                        # the pipe, which checks the pipe's owner. Give the pipes to the user.
                        os.fchown(1, self.identity[0], -1)
                        os.fchown(2, self.identity[0], -1)
                    os.setgroups([])
                    os.setgid(self.identity[1])
                    os.setuid(self.identity[0])
                os.chdir(self.cwd)
                os.execvpe(argv[0], argv, self.env)
            except BaseException:
                pass
            os._exit(127)
        self.live.add(pid)
        os.close(joining)
        try:
            os.read(joined, 1)  # One byte, or end of file when the child is already gone.
        except OSError:
            pass
        os.close(joined)
        for (reader, writer), channel in zip(pipes, ("stdout", "stderr"), strict=False):
            os.close(writer)
            os.set_blocking(reader, False)
            self.selector.register(reader, selectors.EVENT_READ, channel)
        return pid

    def _reap(self) -> None:
        waitid = getattr(os, "waitid", None)
        for target in [-1] if self.reap_all else list(self.live):
            while True:
                try:
                    if waitid is None:  # Portable tests on hosts without waitid; never signal after waitpid.
                        pid, status = os.waitpid(target, os.WNOHANG)
                    else:
                        event = waitid(
                            os.P_ALL if target == -1 else os.P_PID, max(0, target), os.WEXITED | os.WNOHANG | os.WNOWAIT
                        )
                        if event is None:
                            break
                        if event.si_pid == self.main:
                            self._kill_main()
                        pid, status = os.waitpid(event.si_pid, os.WNOHANG)
                except ChildProcessError:
                    if target != -1:
                        self.live.discard(target)
                        self._killed_groups.discard(target)
                    break
                if pid == 0:
                    break
                self._killed_groups.discard(pid)
                if pid in self.live:
                    self.live.discard(pid)
                    self.statuses[pid] = status
                if target != -1:
                    break

    def _pump(self, timeout: float) -> None:
        """Forward workload output to the sink; keep only the first bytes for the report."""
        if not self.selector.get_map():
            self.clock.sleep(timeout)
            return
        for key, _ in self.selector.select(timeout):
            try:
                chunk = os.read(key.fd, 4096)
            except BlockingIOError:
                continue
            except OSError:
                chunk = b""
            if key.data == POWER:
                if not chunk:
                    self.selector.unregister(key.fd)
                    os.close(key.fd)
                elif power_pressed(chunk) and not self.stopping:
                    self.console("power-button", pressed=1)
                    self.request_stop()
                continue
            if not chunk:
                self.selector.unregister(key.fd)
                os.close(key.fd)
                continue
            capture = self.captures[key.data]
            capture.extend(chunk[: MAX_CAPTURE - len(capture)])
            try:
                self.sink(key.data, chunk)
                self._sink_failed = False
            except OSError:
                if not self._sink_failed:  # Once per outage, not once per chunk.
                    self._sink_failed = True
                    self.console("workload-log", writable=0)

    def _step(self, timeout: float | None = None) -> None:
        self._pump(self.tick if timeout is None else timeout)
        self._reap()
        self._restart_tick()

    # --- Hub calls ----------------------------------------------------------------------------
    #
    # A Hub that accepts a connection and then says nothing would otherwise stop everything PID 1
    # does for as long as the socket timeouts add up: the power button, workload output, reaping
    # and restarts. Every call from the loop therefore runs in a child process that only talks to
    # the network; the loop looks at it between steps and kills it at `call_deadline`. The child
    # is an ordinary child of PID 1, so the same `_reap` collects it and nothing is left behind.

    def _offload(self, call) -> dict:
        """Start `call` outside the loop. It returns an outcome of `OUTCOMES`, or any truthy value
        for success. See `_finished`."""
        if self.inline_calls:
            return {"pid": None, "outcome": outcome_of(call())}
        try:
            pid = fork_call(call, alarm=int(self.call_deadline) + 5)
        except OSError:
            # No process to be had (EAGAIN at a pid or memory limit, ENOMEM): the call was not
            # made. For a result delivery that is one unanswered attempt, repeated with the usual
            # doubling delay; a restart-status report is an observation and is dropped.
            if not self._fork_failed:  # Once per shortage.
                self._fork_failed = True
                self.console("hub-call", started=0)
            return {"pid": None, "outcome": UNANSWERED}
        self._fork_failed = False
        self.live.add(pid)
        return {"pid": pid, "until": self.clock.time() + self.call_deadline, "killed": False}

    def _finished(self, task: dict) -> str | None:
        """None while the call runs; then its outcome. Past the deadline it is killed: unanswered."""
        pid = task["pid"]
        if pid is None:
            return task["outcome"]
        if pid in self.live:
            if not task["killed"] and self.clock.time() >= task["until"]:
                task["killed"] = True
                self.console("hub-call", timeout=1, seconds=int(self.call_deadline))
                try:
                    os.kill(pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
            return None
        return status_outcome(self.statuses.pop(pid, 1 << 8))

    def _observe(self, outcome: str) -> None:
        """Tell the client how a call ended. The call ran in a child, which cannot: a client that
        keeps getting no answer looks the Hub's name up again (`HubClient.observe`)."""
        observe = getattr(self.client, "observe", None)
        if observe is not None:
            observe(outcome)

    def _cancel_calls(self) -> None:
        """At shutdown: a pending result stays pending on the state partition for the next boot."""
        tasks = (self._delivery, self._restart_call)
        # Cleared first: waiting for the kill steps the loop, which must not start the next call.
        self._delivery = self._restart_call = self._restart_next = None
        for task in tasks:
            if task is not None and task["pid"] is not None and task["pid"] in self.live:
                try:
                    os.kill(task["pid"], signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                self._settle(task["pid"], "hub-call")
                self.statuses.pop(task["pid"], None)

    def _restart_report(self, restarts: int, code: int, state: str) -> None:
        """Observation only, newest wins: one report in flight, and only the latest one waits."""
        self._restart_next = (restarts, code, state)
        self._restart_tick()

    def _restart_tick(self) -> None:
        if self._restart_call is not None:
            outcome = self._finished(self._restart_call)
            if outcome is None:
                return
            self._restart_call = None
            self._observe(outcome)
        if self._restart_next is not None:
            arguments, self._restart_next = self._restart_next, None
            # False: nothing answered. The report is not repeated; the outcome is for `_observe`.
            self._restart_call = self._offload(lambda: self.client.report_restart(*arguments) is not False)

    def _alive(self, pid: int | None) -> bool:
        return pid is not None and pid in self.live

    def _kill_group(self, pid: int, number: int) -> None:
        try:
            os.killpg(pid, number)
            return
        except (ProcessLookupError, PermissionError):
            pass
        if pid in self.live:
            try:
                os.kill(pid, number)  # No such group: the direct child is still ours to signal.
            except (ProcessLookupError, PermissionError):
                pass

    def _ask_main(self) -> None:
        """The orderly stop: a signal the image declared goes to the leader only, as Docker does it.

        Its other processes may give that signal another meaning, and passing it on is the leader's
        task. Without a declaration the whole group gets SIGTERM.
        """
        declared = self.spec.get("stop_signal")
        if declared is None:
            self._kill_group(self.main, signal.SIGTERM)
        elif self.main in self.live:  # Our uncollected child, so the pid is not anyone else's.
            try:
                os.kill(self.main, declared)
            except (ProcessLookupError, PermissionError):
                pass

    def _kill_main(self) -> None:
        # Keeping the unreaped child reserves both its PID and the group's numeric identity.
        pid = self.main
        if pid is not None and pid in self.live and pid not in self._killed_groups:
            self._kill_group(pid, signal.SIGKILL)
            self._killed_groups.add(pid)

    def _settle(self, pid: int, phase: str) -> bool:
        """Wait a bounded time for a killed child; say so instead of blocking PID 1 forever."""
        until = self.clock.time() + self.kill_grace
        while self._alive(pid) and self.clock.time() < until:
            self._step(0.05)
        if self._alive(pid):
            self.console("stop-unsettled", phase=phase, pid=pid)
            return False
        return True

    def _outputs(self) -> list:
        return [key for key in self.selector.get_map().values() if key.data != POWER]

    def _close_outputs(self) -> None:
        for key in self._outputs():
            self.selector.unregister(key.fd)
            os.close(key.fd)

    def _terminate_everything(self) -> None:
        if self.reap_all:
            terminate_everything(self.console, clock=self.clock, term_grace=self.term_grace, kill_grace=self.kill_grace)

    def _idle(self, seconds: float) -> None:
        until = self.clock.time() + seconds
        while not self.stopping and self.clock.time() < until:
            self._redeliver()
            self._step(min(self.tick, max(0.0, until - self.clock.time())))

    def _text(self, channel: str) -> str:
        return bytes(self.captures[channel]).decode("utf-8", "replace")

    def _report(self, status: str, code=None, *, exit_status=None) -> None:
        """Seal the first result durably, then hand its delivery to `_redeliver`."""
        self._body = self.client.seal(
            status, code, exit_code=exit_status, stdout=self._text("stdout"), stderr=self._text("stderr")
        )
        self._result = (status, code)
        self.undelivered, self._first_attempt = True, True
        self._redeliver_at = self._redeliver_delay = 0.0
        self._redeliver()

    def _redeliver(self) -> None:
        """Deliver the pending result without blocking: start a call, or look at the one in flight.

        An attempt that was not acknowledged is repeated with a doubling delay. What ends the
        attempts for a `ready` result is a repeated refusal after the bootstrap capability
        expired: the Hub acknowledges an identical replay of a result it already stored even
        then, so its refusal means it never stored it and has failed the instance. This guest
        must not keep serving a workload the Hub calls failed: the workload is stopped and PID 1
        holds with `result_undelivered`. One refusal is not taken for that verdict, because the
        Hub puts no mark of its own on a 404 and a proxy in front of it can answer the same:
        `refusals_final` refusals in a row over at least `refusal_span` seconds are required.
        Without an answer nothing is known, and the workload keeps running.
        An error result is not sent again after the expiry; it stays pending.
        """
        self._settle_ledger()
        if not self.undelivered:
            return
        status, code = self._result
        if self._delivery is None:
            if self.clock.time() < self._redeliver_at:
                return
            body = self._body if self._body is not None else self.client.pending()
            if body is None:  # Nothing is pending any more.
                self.undelivered = False
                return
            self._delivery = self._offload(lambda: self.client.send(body))
        outcome = self._finished(self._delivery)
        if outcome is None:
            return
        self._delivery = None
        self._observe(outcome)
        first, self._first_attempt = self._first_attempt, False
        if outcome == ACKNOWLEDGED:
            # What the Hub said is kept here first; writing it down may have to wait for the disk.
            self.undelivered, self._refusals = False, 0
            self._unsettled, self._settle_at, self._settle_delay = True, 0.0, 0.0
            self._settle_ledger()
            self.console("result", status=status, code=code or "-", delivered=1, **({} if first else {"replayed": 1}))
            return
        if first:
            self.console("result", status=status, code=code or "-", delivered=0)
        now = self.clock.time()
        if now >= self.spec["expires_at"] and status != "ready":
            self.undelivered = False
            return
        if now >= self.spec["expires_at"] and outcome == REFUSED:
            if self._refusals == 0:
                self._refused_since = now
                self.console("result-refused", expired=1, needed=self.refusals_final, seconds=int(self.refusal_span))
            self._refusals += 1
            if self._refusals >= self.refusals_final and now - self._refused_since >= self.refusal_span:
                self.undelivered = False
                self.console("result", status=status, code=code or "-", delivered=0, refused=1, expired=1)
                self._stop_main()
                raise ValueError("result_undelivered")
        else:
            self._refusals = 0
        self._redeliver_delay = min(max(self._redeliver_delay * 2, self.redeliver_base), self.redeliver_cap)
        self._redeliver_at = self.clock.time() + self._redeliver_delay

    def _settle_ledger(self) -> None:
        """Write the Hub's acknowledgement to the ledger; on failure try that write again later.

        `settle` rewrites `result.json`. On a full or read-only state partition that raises. The
        workload is healthy and the Hub has its result, so this is a console line and a retry
        with a doubling delay, never the end of supervision. Until it succeeds the ledger says
        `pending`; a reboot then replays the identical bytes, which the Hub acknowledges again.
        """
        if not self._unsettled or self.clock.time() < self._settle_at:
            return
        try:
            self.client.settle()
        except Exception as error:  # OSError (ENOSPC, EROFS, EIO) or an unreadable record.
            if not self._settle_failed:  # Once per outage.
                self._settle_failed = True
                self.console("result-state", recorded=0, error=type(error).__name__[:64])
            self._settle_delay = min(max(self._settle_delay * 2, self.settle_base), self.settle_cap)
            self._settle_at = self.clock.time() + self._settle_delay
            return
        self._unsettled = False
        if self._settle_failed:
            self._settle_failed = False
            self.console("result-state", recorded=1)

    # --- phases -------------------------------------------------------------------------------

    def _probe(self, deadline: float) -> bool:
        pid = self._spawn(self.spec["readiness_argv"], capture=False)
        until = min(self.clock.time() + self.probe_timeout, max(self.clock.time() + 1, deadline))
        while self._alive(pid) and self.clock.time() < until and not self.stopping:
            self._step(0.05)
        if self._alive(pid):
            self._kill_group(pid, signal.SIGKILL)
            self._settle(pid, "probe")
            return False
        return self.statuses.pop(pid, 1) == 0

    def _first_result(self) -> bool:
        """Readiness or one-shot completion, reported once. False ends supervision of the command."""
        deadline = self.spec["expires_at"]
        if self.spec["readiness_argv"]:
            ready = False
            while self.clock.time() < deadline and self._alive(self.main) and not self.stopping:
                if self._probe(deadline):
                    # The probe ran for a while: the workload may have exited, a stop may have been
                    # requested and the deadline may have passed. Ready means none of those.
                    self._step(0)
                    ready = self._alive(self.main) and not self.stopping and self.clock.time() < deadline
                    break
                self._idle(self.probe_interval)
            if self.stopping:
                return False
            if not ready:
                status = self.statuses.get(self.main)
                self._stop_main()
                self._report(
                    "error", "guest_execution_failed", exit_status=None if status is None else exit_code(status)
                )
                return False
            self.retain()
            self._report("ready")
            return True
        while self._alive(self.main) and self.clock.time() < deadline and not self.stopping:
            self._step()
        if self.stopping:
            return False
        if self._alive(self.main):
            self._stop_main()
            self._report("error", "guest_execution_failed")
            return False
        until = self.clock.time() + self.drain_seconds
        while self._outputs() and self.clock.time() < until:
            self._step(0.05)
        code = exit_code(self.statuses[self.main])
        if code == 0:
            self.retain()
            self._report("ready", exit_status=0)
        else:
            self._report("error", "command_failed", exit_status=code)
        return False

    def _stop_main(self) -> None:
        if self.main is None:
            return
        if self._alive(self.main):
            self._ask_main()
            until = self.clock.time() + self.term_grace
            while self._alive(self.main) and self.clock.time() < until:
                self._step(0.05)
        self._kill_main()  # Grace expired; a leader that exited was handled by _reap.
        self._settle(self.main, "command")
        self._close_outputs()

    def _serve(self) -> None:
        """After readiness: restart an exited command while the policy says so, until shutdown."""
        restarting = (self.spec.get("restart") or {}).get("policy") == "unless-stopped"
        delay = self.restart_base
        started = self.clock.time()
        while not self.stopping:
            self._redeliver()
            if self._alive(self.main):
                self._step()
                continue
            if not restarting:
                self.console("command-exited", code=exit_code(self.statuses.get(self.main, 0)))
                break
            until = self.clock.time() + self.drain_seconds
            while self._outputs() and self.clock.time() < until:
                self._step(0.05)
            self._close_outputs()
            code = exit_code(self.statuses.pop(self.main, 127 << 8))
            self.restarts += 1
            if self.clock.time() - started >= self.restart_reset:
                delay = self.restart_base
            waited = self.clock.time()
            self._restart_report(self.restarts, code, "backoff")
            self._idle(max(0.0, delay - (self.clock.time() - waited)))
            delay = min(delay * 2, self.restart_cap)
            if self.stopping:
                break
            # Output of a restarted command still reaches the log; the sealed report is not reopened.
            self.main = self._spawn(self.spec["command"], capture=True)
            started = self.clock.time()
            self._restart_report(self.restarts, code, "running")

    def request_stop(self, *_) -> None:
        self.stopping = True

    def run(self) -> str:
        """Returns "shutdown" after a stop request. A real PID 1 never returns for any other reason."""
        try:
            return self._run()
        except BaseException:
            self._abandon()
            raise
        finally:
            # Also when supervision ends with a failure and PID 1 goes on to hold: a descriptor
            # open for writing would keep the state partition from being remounted read-only.
            close = getattr(self.sink, "close", None)
            if close is not None:
                close()

    def _abandon(self) -> None:
        """Supervision ended with an exception: the workload must not outlive it.

        PID 1 goes on to hold, where nothing reads the workload's output pipes, probes it,
        restarts it or reports about it. A command left running there would look alive and block
        on a full pipe sooner or later. So it is terminated for certain: the orderly stop first,
        and, if that broke off, SIGKILL directly and without the loop, as long as the command
        is still this process's uncollected child.
        """
        main = self.main
        try:
            self._cancel_calls()
        except BaseException:
            pass
        try:
            self._stop_main()
            stopped = True  # It ran to its end: the session was killed and the command collected.
        except BaseException:
            stopped = False
        if main is not None:
            # The fallback, only when the orderly stop broke off and only while the command has
            # not been collected: its pid, which is also its group's, cannot have been given to
            # another process yet. Once it was reaped the number means nothing that is ours, and
            # a signal to it could reach a stranger's group.
            if not stopped and main in self.live:
                if main not in self._killed_groups:
                    self._killed_groups.add(main)
                    try:
                        os.killpg(main, signal.SIGKILL)
                    except OSError:
                        pass
                try:
                    os.kill(main, signal.SIGKILL)
                except OSError:
                    pass
                until = time.monotonic() + self.kill_grace
                while main in self.live and time.monotonic() < until:  # Reaped here, not by the loop.
                    try:
                        if os.waitpid(main, os.WNOHANG)[0] == main:
                            self.live.discard(main)
                        else:
                            time.sleep(0.02)
                    except OSError:
                        self.live.discard(main)
            try:
                self._close_outputs()
            except BaseException:
                pass
            try:
                self.console("command-stopped", reason="supervision_failed")
            except BaseException:
                pass

    def _run(self) -> str:
        for name in ("SIGTERM", "SIGINT", "SIGPWR"):
            if hasattr(signal, name):
                signal.signal(getattr(signal, name), self.request_stop)
        restarting = (self.spec.get("restart") or {}).get("policy") == "unless-stopped"
        if self.resuming and not self.spec["readiness_argv"] and not restarting:
            # Without a readiness probe the first result is the command's own exit: it ran to its
            # end with status 0 before this boot. Running it again is the restart policy's call,
            # and there is none.
            self.console("command-skipped", reason="one_shot_completed", resume=1)
        else:
            self.console("command-start", resume=int(self.resuming))
            self.main = self._spawn(self.spec["command"], capture=True)
            # A rebooted instance keeps its sealed first result: it restores and serves, without a report.
            if self.resuming or self._first_result():
                self._serve()
        while not self.stopping:
            # Nothing left to supervise: stay PID 1, keep reaping and forwarding, until shutdown.
            self._redeliver()
            self._step()
            if not self.reap_all and not self.live and not self._outputs():
                return "idle"
        self.console("shutdown")
        self._settle_at = 0.0
        self._settle_ledger()  # Once more before the disk is closed.
        self._cancel_calls()
        self._stop_main()
        self._terminate_everything()
        if self.reap_all:
            self._reap()
        return "shutdown"
