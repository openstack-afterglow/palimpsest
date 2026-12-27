"""Behavioral image-worker lease, staging, cleanup and recovery boundaries."""

from __future__ import annotations

import base64
import hashlib
import http.client
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import uuid
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from palimpsest_local.image_source_policy import ImageSourcePolicy, ImageSourceRule

from palimpsest_hub import build_worker as worker
from palimpsest_hub import image_executor as image

JOB = "11111111-1111-4111-8111-111111111111"
LEASE = "22222222-2222-4222-8222-222222222222"
SOURCE_POLICY = ImageSourcePolicy((ImageSourceRule("docker.io", "library", "alpine"),))


def sha(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def settings():
    return SimpleNamespace(
        palimpsest_hub_max_blob_bytes=4096,
        palimpsest_hub_build_timeout_seconds=60,
        palimpsest_hub_registry_hosts=("docker.io", "ghcr.io"),
        palimpsest_hub_image_source_policy=SOURCE_POLICY.to_dict(),
        palimpsest_hub_max_context_bytes=1024,
        palimpsest_hub_max_context_expanded_bytes=4096,
        palimpsest_hub_max_context_members=10,
        palimpsest_hub_image_run_network="none",
        palimpsest_hub_image_cgroup_root="/sys/fs/cgroup",
        palimpsest_hub_image_scratch_bytes=256 * 1024**2,
    )


def claim():
    return {
        "id": JOB,
        "lease": LEASE,
        "deadline": "2030-01-01T00:00:00+00:00",
        "timeout_seconds": 60,
        "name": "image",
        "kind": "registry",
        "platform": "linux/amd64",
        "max_output_bytes": 4096,
        "source_policy": SOURCE_POLICY.to_dict(),
        "source_policy_digest": SOURCE_POLICY.digest,
        "request": {
            "reference": "docker.io/library/alpine:3",
            "os_family": "alpine",
            "os_version": "3",
            "metadata": {},
        },
        "context": None,
    }


def result():
    value = {
        "layers": [{"digest": sha(b"hsqsone"), "size_bytes": 7}, {"digest": sha(b"hsqstwo"), "size_bytes": 7}],
        "source": {"root_digest": sha(b"root"), "manifest_digest": sha(b"manifest"), "config_digest": sha(b"config")},
        "runtime": {"entrypoint": [], "cmd": ["/bin/true"], "env": [], "working_dir": "/", "user": "0"},
    }
    from palimpsest_local.image_manifest import manifest_from_result

    value["manifest"] = manifest_from_result(value, os_family="alpine", os_version="3", source_kind="registry")
    value["manifest"]["source"]["metadata"] = {
        "source_policy": SOURCE_POLICY.to_dict(),
        "source_policy_digest": SOURCE_POLICY.digest,
    }
    return value


class Response:
    def __init__(self, status, value=None):
        self.status = status
        self.body = io.BytesIO(json.dumps(value or {}).encode())

    def getheader(self, key, default=None):
        return default

    def read1(self, size):
        return self.body.read(size)


class Transport:
    def __init__(self, responses, journal, events):
        self.responses = list(responses)
        self.journal = journal
        self.events = events
        self.calls = []

    @contextmanager
    def request(self, method, path, **kwargs):
        self.calls.append((method, path))
        self.events.append((method, path))
        if path.endswith("/claim"):
            protocol = "image" if "/image-worker/" in path else "recipe"
            pending = self.journal.load()
            assert pending["phase"] == "claim_pending" and pending["protocol"] == protocol
            assert kwargs["headers"] == worker.BuildWorker._claim_headers(pending)
        body = kwargs.get("body")
        if hasattr(body, "read"):
            data = bytearray()
            for part in iter(body.read, b""):
                data.extend(part)
            assert bytes(data) in (b"hsqsone", b"hsqstwo")
        response = self.responses.pop(0)
        if callable(response):
            response = response()
        if isinstance(response, Exception):
            raise response
        yield response


@pytest.fixture
def harness(tmp_path, monkeypatch):
    journal = worker.Journal(tmp_path / "worker")
    events = []
    executions = []

    def execute(instance, admitted, record, deadline):
        executions.append(record["id"])
        directory = journal.job_dir(record)
        directory.mkdir(mode=0o700)
        path = directory / "outputs.pack"
        path.write_bytes(b"hsqsonehsqstwo" + bytes(4096 - 14))
        path.chmod(0o600)
        record["output_reserve_bytes"] = 4096
        record["phase"] = "executing"
        journal.save(record)
        return result()

    def helper(arguments, timeout, stop=None, log=None, *, module=None):
        assert arguments[0] == "cleanup"
        assert module == "palimpsest_local.hub_image_builder"
        events.append(("cleanup", arguments[1]))
        return b""

    monkeypatch.setattr(image, "build", execute)
    monkeypatch.setattr(worker, "run_executor", helper)

    def make(responses):
        transport = Transport(responses, journal, events)
        return worker.BuildWorker(settings(), transport, journal, threading.Event()), transport

    yield SimpleNamespace(make=make, journal=journal, events=events, executions=executions)
    journal.close()


def publication_status(state="building", *, staged=(), bound=True):
    from palimpsest_hub.services.digest import compute_config_digest

    return {
        "id": JOB,
        "status": state,
        "result": result() if state == "complete" else None,
        "publication": {
            "version": 1,
            "deadline": "2030-01-01T00:00:00+00:00",
            "result_digest": compute_config_digest(result()) if bound else None,
            "staged_outputs": list(staged),
        },
    }


def publication_responses():
    return [
        Response(200, publication_status(bound=False)),
        Response(200, publication_status()),
        Response(200),
        Response(200),
        Response(200, publication_status(staged=result()["layers"])),
        complete(),
        complete(),
    ]


def complete():
    return Response(200, publication_status("complete", staged=result()["layers"]))


class Queues(Transport):
    """Both Hub queues behind the claim routes of any Hub version; every claimed job is reported failed."""

    def __init__(self, journal, waiting):
        super().__init__([], journal, [])
        self.waiting, self.claimed, self.stored = dict(waiting), [], []

    @contextmanager
    def request(self, method, path, **kwargs):
        protocol = "image" if "/image-worker/" in path else "recipe"
        if path.endswith("/claim"):
            pending = self.journal.load()
            self.stored.append(set(pending))
            assert (method, pending["protocol"]) == ("POST", protocol)
            if not self.waiting[protocol]:
                yield Response(204)
                return
            self.waiting[protocol] -= 1
            self.claimed.append(protocol)
            yield Response(202, {"id": str(uuid.uuid4()), "lease": str(uuid.uuid4())})  # An invalid descriptor.
        else:
            yield Response(200, {"id": path.split("/")[4], "status": "error"})


@pytest.mark.parametrize(
    "waiting,expected",
    [
        ({"image": 9, "recipe": 2}, ["image", "recipe", "image", "recipe", "image", "image"]),
        ({"image": 1, "recipe": 9}, ["image", "recipe", "recipe", "recipe", "recipe", "recipe"]),
        ({"image": 9, "recipe": 0}, ["image"] * 6),
    ],
)
def test_neither_queue_starves_the_other(harness, waiting, expected):
    hub = Queues(harness.journal, waiting)
    instance = worker.BuildWorker(settings(), hub, harness.journal, threading.Event())
    for _ in expected:
        assert instance.process_one()
    assert hub.claimed == expected
    # The turn is kept in memory: the journal stays readable for the previous worker version.
    assert all(keys == {"phase", "protocol", "channel", "sequence"} for keys in hub.stored)


def test_a_job_settled_after_a_restart_has_had_its_turn(harness):
    hub = Queues(harness.journal, {"image": 9, "recipe": 9})
    harness.journal.save(harness.journal.begin_claim("image") | {"phase": "claimed", "id": JOB, "lease": LEASE})
    instance = worker.BuildWorker(settings(), hub, harness.journal, threading.Event())
    assert instance.process_one() and hub.claimed == ["recipe"]


def test_image_executes_once_cleanup_precedes_all_uploads_and_finalizes_ordered_layers(harness):
    instance, transport = harness.make([Response(202, claim()), *publication_responses()])
    assert instance.process_one()
    assert harness.executions == [JOB]
    assert [method for method, _ in transport.calls] == ["POST", "GET", "POST", "PUT", "PUT", "GET", "POST", "GET"]
    assert transport.calls[3][1].endswith("/outputs/" + sha(b"hsqsone"))
    assert transport.calls[4][1].endswith("/outputs/" + sha(b"hsqstwo"))
    assert harness.events[1][0] == "cleanup"
    assert harness.journal.load() is None


def test_image_claim_above_the_worker_limit_executes_with_the_worker_limit(harness, monkeypatch):
    # The path that failed in production: the claim was refused in `process_one` and the job
    # ended as `build_failed` before the executor started.
    seen, execute = [], image.build

    def recording(instance, admitted, record, deadline):
        seen.append(admitted["max_output_bytes"])
        return execute(instance, admitted, record, deadline)

    monkeypatch.setattr(image, "build", recording)
    offered = {**claim(), "max_output_bytes": 100 * 1024**3}
    instance, _ = harness.make([Response(202, offered), *publication_responses()])
    assert instance.process_one()
    assert harness.executions == [JOB] and seen == [4096] and harness.journal.load() is None


def test_empty_image_queue_falls_back_to_recipe_only_after_durable_204(harness):
    instance, transport = harness.make([Response(204), Response(204)])
    assert not instance.process_one()
    assert transport.calls == [("POST", "/v1/image-worker/claim"), ("POST", "/v1/build-worker/claim")]
    assert harness.journal.load() is None


def test_deadline_interrupted_image_poll_settles_empty_without_fallback(harness, caplog):
    def disconnected():
        raise worker.ResponseWaitDeadline("deadline expired") from http.client.RemoteDisconnected("private diagnostic")

    def settle_empty():
        pending = harness.journal.load()
        return Response(200, {**{k: pending[k] for k in ("channel", "protocol", "sequence")}, "claim": None})

    caplog.set_level("INFO", logger=worker.__name__)
    instance, transport = harness.make([disconnected, settle_empty])
    assert instance.process_one()
    assert transport.calls == [("POST", "/v1/image-worker/claim"), ("GET", "/v1/image-worker/claim")]
    assert harness.journal.load() is None and not harness.executions
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        (
            "INFO",
            f"Worker claim response settled empty protocol=image channel={harness.journal.cursor['channel']} sequence=1 cause=BuildTimeout",
        )
    ]


@pytest.mark.parametrize("response", [OSError("lost claim"), Response(500), Response(202, {"id": JOB})])
def test_uncertain_image_claim_never_falls_back_or_replays(harness, response):
    instance, transport = harness.make([response, Response(503)])
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    pending = harness.journal.load()
    assert pending["phase"] == "claim_pending" and pending["protocol"] == "image"
    assert worker._uuid(pending["channel"]) and pending["sequence"] == 1
    restarted, other = harness.make([Response(503)])
    with pytest.raises(worker.WorkerHalted, match="claim outcome uncertain"):
        restarted.process_one()
    assert [method for method, _ in transport.calls] == ["POST", "GET"]
    assert [method for method, _ in other.calls] == ["GET"]
    assert not harness.executions and harness.journal.load() == pending


def test_lost_staged_output_response_retains_image_protocol_and_never_restages(harness):
    instance, transport = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            OSError("lost output"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    record = harness.journal.load()
    assert record["protocol"] == "image" and record["phase"] == "output_pending"
    restarted, other = harness.make([complete(), Response(204), Response(204)])
    assert not restarted.process_one()
    assert harness.executions == [JOB]
    assert [method for method, _ in other.calls] == ["GET", "POST", "POST"]
    assert all(method != "PUT" for method, _ in other.calls)


def test_completed_provenance_conflict_holds_without_disposing(harness):
    wrong = result()
    wrong["runtime"]["cmd"] = ["changed"]
    instance, _ = harness.make(
        [
            Response(202, claim()),
            *publication_responses()[:-1],
            Response(200, {"id": JOB, "status": "complete", "result": wrong}),
        ]
    )
    with pytest.raises(worker.WorkerHalted, match="retained") as failed:
        instance.process_one()
    assert "conflicts" in str(failed.value.__cause__)
    assert harness.journal.load()["phase"] == "output_pending"


def test_cleanup_failure_never_stages_or_fails_remote_job(harness, monkeypatch):
    def failed(*args, **kwargs):
        raise RuntimeError("cgroup populated")

    monkeypatch.setattr(worker, "run_executor", failed)
    instance, transport = harness.make([Response(202, claim())])
    with pytest.raises(worker.WorkerHalted, match="cleanup"):
        instance.process_one()
    assert [method for method, _ in transport.calls] == ["POST"]
    assert harness.journal.load()["phase"] == "executing"


@pytest.mark.parametrize("reference", ["localhost/a", "127.0.0.1/a", "docker.io:443/a", "https://docker.io/a"])
def test_worker_revalidates_registry_allowlist_before_execution(reference):
    value = claim()
    value["request"]["reference"] = reference
    with pytest.raises(ValueError):
        image.validate_claim(value, settings())


def test_context_claim_requires_exact_digest_descriptor_binding():
    value = claim()
    value.update(
        kind="dockerfile",
        request={"dockerfile": "FROM scratch\nCOPY . /app\n", "context_digest": sha(b"context")},
        context={"digest": sha(b"different"), "size_bytes": 10},
    )
    with pytest.raises(ValueError, match="context"):
        image.validate_claim(value, settings())


def test_claim_output_limit_is_the_smaller_of_the_api_and_worker_limits():
    # A deployment ran the worker with a 4 GiB limit under an API that offers 100 GiB. The recipe
    # protocol takes the smaller value; the image protocol refused every claim as `build_failed`.
    value = claim()
    value.update(kind="dockerfile", request={"dockerfile": "FROM scratch\n"}, max_output_bytes=100 * 1024**3)
    assert image.validate_claim(value, settings())["max_output_bytes"] == 4096
    value["max_output_bytes"] = 1024
    assert image.validate_claim(value, settings())["max_output_bytes"] == 1024
    for invalid in (0, -1, "4096", True, 2**63):
        value["max_output_bytes"] = invalid
        with pytest.raises(ValueError, match="size"):
            image.validate_claim(value, settings())


@pytest.mark.parametrize(
    "mutation", ["missing", "empty", "digest", "widened", "operator-revoked", "request-policy", "other-repository"]
)
def test_claim_source_policy_cannot_be_missing_forged_or_widened(mutation):
    value = claim()
    operator = settings()
    if mutation == "missing":
        value.pop("source_policy")
    elif mutation == "empty":
        empty = ImageSourcePolicy()
        value.update(source_policy=empty.to_dict(), source_policy_digest=empty.digest)
    elif mutation == "digest":
        value["source_policy_digest"] = sha(b"not this policy")
    elif mutation == "widened":
        widened = ImageSourcePolicy(
            (
                *SOURCE_POLICY.rules,
                ImageSourceRule("ghcr.io", "other", "image"),
            )
        )
        value.update(source_policy=widened.to_dict(), source_policy_digest=widened.digest)
    elif mutation == "operator-revoked":
        operator.palimpsest_hub_image_source_policy = ImageSourcePolicy().to_dict()
    elif mutation == "request-policy":
        value["request"]["source_policy"] = SOURCE_POLICY.to_dict()
    else:
        value["request"]["reference"] = "docker.io/library/alpine-other:3"
    with pytest.raises(ValueError, match="source|policy"):
        image.validate_claim(value, operator)


def test_result_rejects_total_layer_size_and_noncanonical_provenance():
    with pytest.raises(ValueError, match="exceeds"):
        image.validate_result(result(), 10)
    value = result()
    value["source"]["config_digest"] = "sha256:" + "A" * 64
    with pytest.raises(ValueError):
        image.validate_result(value, 100)


@pytest.mark.parametrize(
    "key,value",
    [
        ("entrypoint", ["arg"] * 257),
        ("cmd", ["arg"] * 257),
        ("env", ["A=" + "x" * 16385]),
        ("user", "u" * 257),
    ],
)
def test_image_runtime_rejected_before_unrecoverable_output_staging(key, value):
    descriptor = result()
    descriptor["runtime"][key] = value
    with pytest.raises(ValueError, match="runtime"):
        image.validate_result(descriptor, 4096)


def test_image_completion_escape_expansion_is_bounded_before_output_staging():
    descriptor = result()
    descriptor["runtime"]["env"] = ["A=" + "\u2603" * 4000] * 32
    descriptor["manifest"]["runtime"]["env"] = descriptor["runtime"]["env"]
    with pytest.raises(ValueError):
        image.validate_result(descriptor, 4096)


@pytest.mark.parametrize("damage", ["second-digest", "truncated-reserve", "oversized-reserve", "missing-reserve"])
def test_packed_output_is_fully_pinned_before_any_mutation(tmp_path, damage):
    journal = worker.Journal(tmp_path / "worker")
    record = {"id": JOB, "lease": LEASE, "phase": "executing", "protocol": "image", "output_reserve_bytes": 4096}
    directory = journal.job_dir(record)
    directory.mkdir(mode=0o700)
    payload = b"hsqsonehsqstwo" + bytes(4096 - 14)
    if damage == "second-digest":
        payload = payload[:7] + b"hsqsbAD" + payload[14:]
    elif damage == "truncated-reserve":
        payload = payload[:-1]
    elif damage == "oversized-reserve":
        payload += b"x"
    if damage != "missing-reserve":
        (directory / "outputs.pack").write_bytes(payload)
        (directory / "outputs.pack").chmod(0o600)

    class NoMutations:
        def request(self, *args, **kwargs):
            pytest.fail("invalid packed output reached remote mutation")

    instance = SimpleNamespace(settings=settings(), journal=journal, transport=NoMutations(), stop=threading.Event())
    try:
        with pytest.raises((worker.BuildFailed, FileNotFoundError)):
            image.upload(instance, record, result(), float("inf"))
        assert record["phase"] == "executing"
    finally:
        journal.close()


def test_worker_scratch_default_and_bounds_are_separate_from_blob_retention():
    from palimpsest_hub.config import BuildWorkerSettings

    values = {
        "palimpsest_hub_url": "https://hub.example.test",
        "palimpsest_hub_build_worker_key_file": "/private/key",
        "palimpsest_hub_build_work_path": "/private/scratch",
    }
    parsed = BuildWorkerSettings(_env_file=None, **values)
    assert parsed.palimpsest_hub_image_scratch_bytes == 4 * 1024**3
    assert parsed.palimpsest_hub_image_scratch_bytes < parsed.palimpsest_hub_max_blob_bytes
    for capacity in (0, 256 * 1024**2 - 1, 64 * 1024**3 + 1):
        with pytest.raises(ValueError):
            BuildWorkerSettings(_env_file=None, **values, palimpsest_hub_image_scratch_bytes=capacity)


def test_packed_range_eof_never_reads_adjacent_layer_or_reserved_padding(tmp_path):
    path = tmp_path / "outputs.pack"
    path.write_bytes(b"hsqsonehsqstwo" + bytes(100))
    with path.open("rb") as stream:
        first = image._PackedRange(stream, 0, 7, 114)
        assert first.read(4) == b"hsqs"
        assert first.read(100) == b"one"
        assert first.read(1) == b""
        second = worker.PinnedBody(image._PackedRange(stream, 7, 7, 114), 7, float("inf"))
        assert b"".join(iter(second.read, b"")) == b"hsqstwo"


@pytest.mark.parametrize("change", ["truncate", "grow"])
def test_packed_range_rechecks_pinned_size_before_every_read_including_eof(tmp_path, change):
    path = tmp_path / "outputs.pack"
    path.write_bytes(b"hsqsone" + bytes(100))
    with path.open("rb") as stream:
        span = image._PackedRange(stream, 0, 7, 107)
        assert span.read(4) == b"hsqs"
        with path.open("r+b") as mutation:
            mutation.truncate(5 if change == "truncate" else 108)
        with pytest.raises(worker.BuildFailed, match="changed"):
            span.read(100)


def test_packed_range_rejects_span_beyond_pinned_reserve(tmp_path):
    path = tmp_path / "outputs.pack"
    path.write_bytes(b"hsqsone")
    with path.open("rb") as stream, pytest.raises(worker.BuildFailed, match="span"):
        image._PackedRange(stream, 3, 7, 7)


@pytest.mark.parametrize("accepted", [False, True])
def test_image_response_loss_settles_exact_outcome_without_recipe_fallback(harness, accepted):
    def recovery():
        pending = harness.journal.load()
        return Response(
            200,
            {
                **{key: pending[key] for key in ("channel", "sequence", "protocol")},
                "claim": {"id": JOB, "lease": LEASE} if accepted else None,
            },
        )

    responses = [OSError("lost image claim response"), recovery]
    if accepted:
        responses += [Response(200, {"id": JOB, "status": "error"}), Response(200, {"id": JOB, "status": "error"})]
    instance, transport = harness.make(responses)
    assert instance.process_one()
    assert transport.calls[:2] == [("POST", "/v1/image-worker/claim"), ("GET", "/v1/image-worker/claim")]
    assert all("/build-worker/" not in route for _, route in transport.calls)
    assert not harness.executions and harness.journal.load() is None
    assert harness.journal.cursor["sequence"] == 1


def test_image_restart_recovers_exact_lease_without_execution(harness):
    pending = harness.journal.begin_claim("image")
    instance, transport = harness.make(
        [
            Response(
                200,
                {
                    **{key: pending[key] for key in ("channel", "sequence", "protocol")},
                    "claim": {"id": JOB, "lease": LEASE},
                },
            ),
            Response(200, {"id": JOB, "status": "error"}),
            Response(200, {"id": JOB, "status": "error"}),
        ]
    )
    instance.reconcile()
    assert transport.calls == [
        ("GET", "/v1/image-worker/claim"),
        ("POST", f"/v1/image-worker/jobs/{JOB}/fail"),
        ("GET", f"/v1/image-worker/jobs/{JOB}"),
    ]
    assert not harness.executions and harness.journal.load() is None


def test_real_failed_executor_tail_survives_cleanup_disposal_and_next_idle_claim(tmp_path, monkeypatch, caplog):
    journal = worker.Journal(tmp_path / "worker")
    events = []
    payloads = []
    actual_popen = subprocess.Popen
    actual_executor = worker.run_executor
    attempt = 0

    class PrivateTransport(Transport):
        @contextmanager
        def request(self, method, path, **kwargs):
            if path.endswith("/fail"):
                payloads.append(json.loads(kwargs["body"]))
                assert not journal.job_dir({"id": JOB}).joinpath("scratch").exists()
            with super().request(method, path, **kwargs) as response:
                yield response

    def launch(argv, **kwargs):
        nonlocal attempt
        attempt += 1
        assert kwargs["env"] == worker.EXECUTOR_ENV
        assert "PALIMPSEST_HUB_BUILD_WORKER_KEY" not in kwargs["env"]
        # A real failing process emits far more than one retained window. Final
        # stderr (not a mocked error string) must survive the entire worker path.
        code = (
            "import os, pathlib, sys; "
            "d=pathlib.Path(sys.argv[1]).parent; (d/'scratch').mkdir(); "
            "[(d/n).write_bytes(b'prefix'+b'x'*200000+b'private-tool-tail') "
            "for n in ('buildctl.log','buildkitd.log')]; "
            "[(d/n).chmod(0o600) for n in ('buildctl.log','buildkitd.log')]; "
            "os.write(2,b'discarded-prefix'+b'x'*200000+b'private-recipe-path-tail-'+sys.argv[2].encode()); "
            "raise SystemExit(1)"
        )
        return actual_popen([sys.executable, "-I", "-c", code, argv[-2], str(attempt)], **kwargs)

    def executor(arguments, timeout, stop=None, log=None, *, module=None):
        if arguments[0] == "cleanup":
            directory = journal.job_dir({"id": JOB})
            assert (directory / "executor.log").stat().st_size == worker.LOG_LIMIT
            shutil.rmtree(directory / "scratch")
            events.append(("cleanup", str(directory)))
            return b""
        return actual_executor(arguments, timeout, stop, log, module=module)

    monkeypatch.setenv("PALIMPSEST_HUB_BUILD_WORKER_KEY", "never-copy-worker-key")
    monkeypatch.setattr(worker.subprocess, "Popen", launch)
    monkeypatch.setattr(worker, "run_executor", executor)
    transport = PrivateTransport(
        [
            response
            for empty in ([], [Response(204)])  # After an image job the recipe queue is asked first.
            for response in (
                *empty,
                Response(202, claim()),
                Response(200),
                Response(200, {"id": JOB, "status": "error"}),
            )
        ],
        journal,
        events,
    )
    instance = worker.BuildWorker(settings(), transport, journal, threading.Event())
    try:
        for ordinal in (1, 2):
            assert instance.process_one()
            artifact = journal.root / image.FAILURE_FILE
            raw = artifact.read_bytes()
            assert len(raw) <= image.FAILURE_LIMIT
            assert artifact.stat().st_mode & 0o777 == 0o600
            retained = json.loads(raw)
            tails = {key: base64.b64decode(value) for key, value in retained["tails_base64"].items()}
            assert set(tails) == {"executor.log", "buildctl.log", "buildkitd.log"}
            assert all(len(value) == worker.LOG_LIMIT for value in tails.values())
            assert tails["executor.log"].endswith(f"private-recipe-path-tail-{ordinal}".encode())
            assert tails["buildctl.log"].endswith(b"private-tool-tail")
            assert all(b"prefix" not in value for value in tails.values())
            assert b"never-copy-worker-key" not in raw
            assert not journal.job_dir({"id": JOB}).exists()
            assert journal.load() is None
            assert {path.name for path in journal.root.iterdir()} == {"worker.lock", "worker.json", image.FAILURE_FILE}
        assert journal.cursor["sequence"] == 3
        assert payloads == [{"error_code": "build_failed"}] * 2
        assert "private-recipe" not in caplog.text and "private-tool" not in caplog.text
    finally:
        journal.close()


@pytest.mark.parametrize("damage", ["symlink", "hardlink", "permissions", "oversize"])
def test_idle_journal_rejects_unsafe_diagnostic_artifact(tmp_path, damage):
    journal = worker.Journal(tmp_path / "worker")
    artifact = journal.root / image.FAILURE_FILE
    protected = tmp_path / "protected"
    protected.write_bytes(b"private unrelated content")
    protected.chmod(0o600)
    if damage == "symlink":
        artifact.symlink_to(protected)
    elif damage == "hardlink":
        os.link(protected, artifact)
    else:
        artifact.write_bytes(b"x" * (image.FAILURE_LIMIT + 1) if damage == "oversize" else b"private")
        artifact.chmod(0o600 if damage == "oversize" else 0o644)
    try:
        with pytest.raises((worker.WorkerHalted, OSError)):
            journal.load()
        assert protected.read_bytes() == b"private unrelated content"
    finally:
        journal.close()


def test_uncommitted_diagnostics_never_replace_previous_evidence_or_journal(tmp_path):
    journal = worker.Journal(tmp_path / "worker")
    journal.begin_claim("image")
    journal.clear()
    original = journal.path.read_bytes()
    target = journal.root / image.FAILURE_FILE
    target.write_bytes(b"committed failure")
    target.chmod(0o600)
    temporary = journal.root / (image.FAILURE_FILE + ".new")
    temporary.write_bytes(b"partial replacement")
    temporary.chmod(0o600)
    try:
        assert journal.load() is None
        assert target.read_bytes() == b"committed failure"
        assert not temporary.exists()
        assert journal.path.read_bytes() == original
    finally:
        journal.close()


def test_cleanup_failure_does_not_read_or_replace_private_evidence(harness, monkeypatch):
    def failed(instance, admitted, record, deadline):
        directory = instance.journal.job_dir(record)
        directory.mkdir(mode=0o700)
        record["phase"] = "executing"
        instance.journal.save(record)
        raise worker.BuildFailed("private failure")

    def unsafe_cleanup(*args, **kwargs):
        raise worker.BuildFailed("owned namespace still populated")

    def forbidden(*args, **kwargs):
        pytest.fail("evidence read before cleanup quiescence")

    monkeypatch.setattr(image, "build", failed)
    monkeypatch.setattr(worker, "run_executor", unsafe_cleanup)
    monkeypatch.setattr(image, "retain_failure", forbidden)
    instance, transport = harness.make([Response(202, claim())])
    with pytest.raises(worker.WorkerHalted, match="cleanup"):
        instance.process_one()
    assert len(transport.calls) == 1


@pytest.mark.parametrize("accepted", [False, True])
def test_lost_put_recovers_authoritative_exact_stages_without_rebuilding(harness, accepted):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            TimeoutError("private socket detail"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    record = harness.journal.load()
    assert record["publication"]["outputs"][sha(b"hsqsone")] == "attempted"
    retained = json.loads((harness.journal.root / image.FAILURE_FILE).read_bytes())
    assert retained["publication_failure"] == {
        "operation": "stage",
        "http_status": None,
        "category": "TimeoutError",
        "errno": None,
    }
    assert "private socket" not in json.dumps(retained)
    staged = result()["layers"][:1] if accepted else []
    responses = [Response(200, publication_status(staged=staged))]
    responses += [Response(200) for _ in range(1 if accepted else 2)]
    responses += [
        Response(200, publication_status(staged=result()["layers"])),
        complete(),
        complete(),
        Response(204),
        Response(204),
    ]
    restarted, transport = harness.make(responses)
    assert not restarted.process_one()
    uploads = [path for method, path in transport.calls if method == "PUT"]
    assert uploads == [
        "/v1/image-worker/jobs/" + JOB + "/outputs/" + item["digest"]
        for item in result()["layers"][1 if accepted else 0 :]
    ]
    assert harness.executions == [JOB]
    assert harness.journal.load() is None


def test_lost_complete_replays_only_after_authoritative_bound_ready_receipt(harness):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            *publication_responses()[:-2],
            TimeoutError("private completion detail"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    assert harness.journal.load()["publication"]["completion"] == "attempted"
    restarted, transport = harness.make(
        [
            Response(200, publication_status(staged=result()["layers"])),
            Response(200, publication_status(staged=result()["layers"])),
            complete(),
            complete(),
            Response(204),
            Response(204),
        ]
    )
    assert not restarted.process_one()
    assert all(method != "PUT" for method, _ in transport.calls)
    assert [path for method, path in transport.calls if method == "POST" and path.endswith("/complete")] == [
        "/v1/image-worker/jobs/" + JOB + "/complete"
    ]
    assert harness.executions == [JOB]


def test_legacy_output_pending_binds_exact_intent_before_continuing(harness):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            TimeoutError("lost first output"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    legacy = harness.journal.load()
    del legacy["publication"]
    harness.journal.save(legacy)
    staged = result()["layers"][:1]
    restarted, transport = harness.make(
        [
            Response(200, publication_status(staged=staged, bound=False)),
            Response(200, publication_status(staged=staged)),
            Response(200),
            Response(200, publication_status(staged=result()["layers"])),
            complete(),
            complete(),
            Response(204),
            Response(204),
        ]
    )
    assert not restarted.process_one()
    assert transport.calls[:3] == [
        ("GET", "/v1/image-worker/jobs/" + JOB),
        ("POST", "/v1/image-worker/jobs/" + JOB + "/publication-intent"),
        ("PUT", "/v1/image-worker/jobs/" + JOB + "/outputs/" + sha(b"hsqstwo")),
    ]
    assert harness.executions == [JOB]


@pytest.mark.parametrize(
    "bound,staged",
    [
        (False, ()),
        (True, ()),
        (True, result()["layers"][:1]),
        (True, result()["layers"]),
    ],
)
def test_recovered_publication_holds_revoked_policy_despite_old_api_receipt(harness, bound, staged):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            TimeoutError("lost first output"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    saved = harness.journal.load()
    packed = harness.journal.job_dir(saved) / "outputs.pack"
    original_bytes = packed.read_bytes()
    restarted, transport = harness.make([Response(200, publication_status(bound=bound, staged=staged))])
    restarted.settings.palimpsest_hub_image_source_policy = ImageSourcePolicy().to_dict()

    with pytest.raises(worker.WorkerHalted, match="retained") as failed:
        restarted.reconcile()

    assert "source policy changed" in str(failed.value.__cause__)
    assert transport.calls == [("GET", "/v1/image-worker/jobs/" + JOB)]
    retained = harness.journal.load()
    assert retained["phase"] == "output_pending"
    assert retained["output"] == saved["output"]
    assert retained["publication"] == saved["publication"]
    assert packed.read_bytes() == original_bytes
    assert harness.executions == [JOB]


@pytest.mark.parametrize("state", ["complete", "error"])
def test_recovered_terminal_publication_settles_after_worker_policy_revocation(harness, state):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            TimeoutError("lost first output"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    directory = harness.journal.job_dir(harness.journal.load())
    # Terminal receipts must settle without requiring packed output to survive.
    (directory / "outputs.pack").unlink()
    restarted, transport = harness.make([Response(200, publication_status(state, bound=state == "complete"))])
    restarted.settings.palimpsest_hub_image_source_policy = ImageSourcePolicy().to_dict()

    restarted.reconcile()

    assert transport.calls == [("GET", "/v1/image-worker/jobs/" + JOB)]
    assert harness.journal.load() is None
    assert not directory.exists()
    assert harness.executions == [JOB]


@pytest.mark.parametrize(
    "revoke_at,expected_methods",
    [
        (1, ["POST", "GET"]),
        (2, ["POST", "GET", "POST"]),
        (3, ["POST", "GET", "POST", "PUT"]),
        (4, ["POST", "GET", "POST", "PUT", "PUT", "GET"]),
        (5, ["POST", "GET", "POST", "PUT", "PUT", "GET"]),
    ],
)
def test_current_worker_policy_fences_each_publication_mutation(harness, revoke_at, expected_methods):
    responses = [Response(202, claim()), *publication_responses()]
    received = responses[revoke_at]

    def revoke():
        instance.settings.palimpsest_hub_image_source_policy = ImageSourcePolicy().to_dict()
        return received

    responses[revoke_at] = revoke
    instance, transport = harness.make(responses)
    with pytest.raises(worker.WorkerHalted, match="retained") as failed:
        instance.process_one()

    assert "source policy changed" in str(failed.value.__cause__)
    assert [method for method, _ in transport.calls] == expected_methods
    retained = harness.journal.load()
    assert retained["phase"] == "output_pending"
    assert retained["output"] == result()
    assert retained["publication"]["completion"] == "unattempted"
    assert (harness.journal.job_dir(retained) / "outputs.pack").read_bytes() == (b"hsqsonehsqstwo" + bytes(4096 - 14))
    assert harness.executions == [JOB]


def test_changed_authoritative_result_fingerprint_never_mutates_or_disposes(harness):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            TimeoutError("lost output"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    conflicting = publication_status()
    conflicting["publication"]["result_digest"] = sha(b"different")
    restarted, transport = harness.make([Response(200, conflicting)])
    with pytest.raises(worker.WorkerHalted):
        restarted.process_one()
    assert transport.calls == [("GET", "/v1/image-worker/jobs/" + JOB)]
    assert harness.journal.job_dir(harness.journal.load()).exists()


def test_restart_receipt_wait_uses_saved_lease_after_more_than_ten_seconds(harness, monkeypatch):
    instance, _ = harness.make(
        [
            Response(202, claim()),
            Response(200, publication_status(bound=False)),
            Response(200, publication_status()),
            TimeoutError("original lost PUT response"),
        ]
    )
    with pytest.raises(worker.WorkerHalted):
        instance.process_one()
    saved = harness.journal.load()
    old_failure = saved["publication_failure"].copy()
    clock = [100.0]
    monkeypatch.setattr(image.time, "monotonic", lambda: clock[0])
    response = publication_status("complete", staged=result()["layers"])
    restarted, transport = harness.make([Response(200, response)])
    original_request = transport.request

    @contextmanager
    def slow_status(method, path, **kwargs):
        assert method == "GET"
        assert kwargs["wait_for_response"] is True
        assert kwargs["deadline"] is not None
        assert kwargs["deadline"] > clock[0] + 30
        # Model the already-running server's CAS commit taking twenty seconds
        # after restart. No real sleep, resource mutation or lease reset.
        clock[0] += 20
        assert clock[0] < kwargs["deadline"]
        with original_request(method, path, **kwargs) as received:
            yield received

    monkeypatch.setattr(transport, "request", slow_status)
    restarted.reconcile()
    assert harness.journal.load() is None
    retained = json.loads((harness.journal.root / image.FAILURE_FILE).read_bytes())
    assert retained["publication_failure"] == old_failure
    assert harness.executions == [JOB]


def test_worker_result_requires_full_manifest_and_rejects_private_runtime_contradictions():
    value = result()
    value.pop("manifest")
    with pytest.raises(ValueError, match="invalid image result"):
        image.validate_result(value, 4096)
    value = result()
    value["manifest"]["runtime"]["env"] = ["TOKEN=altered-after-conversion"]
    with pytest.raises(ValueError, match="contradicts"):
        image.validate_result(value, 4096)
    value = result()
    value["manifest"]["layers"][1]["parent_id"] = None
    with pytest.raises(ValueError, match="parent chain"):
        image.validate_result(value, 4096)
