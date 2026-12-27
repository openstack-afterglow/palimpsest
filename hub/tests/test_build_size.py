"""Size classes for build scheduling: classification, bounded lookups and the claims that depend on them."""

import asyncio
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select, text

# The shared fixture and helpers of the image-job tests.
from test_image_jobs import HUMAN, WORKER, claim_headers, context_tar, digest, enqueue, images  # noqa: F401

from palimpsest_hub.image_models import PalimpsestHubImageJob, PalimpsestHubImageJobSize
from palimpsest_hub.models import PalimpsestHubBuild
from palimpsest_hub.services import build_size, registry_size
from palimpsest_hub.services import image_jobs as service

# ruff: noqa: F811

SMALL_WORKER = {"X-Palimpsest-Worker-Capacity": "small"}


@pytest.fixture
def scheduling(images, monkeypatch):
    images.settings.palimpsest_hub_build_capacity_scheduling = True
    images.lookups, images.size = [], 10

    async def lookup(request):
        images.lookups.append(request)
        return images.size

    monkeypatch.setattr(build_size, "_lookup", lookup)
    return images


async def build(h, dockerfile, **values):
    body = {"request_id": str(uuid4()), "name": "built", "dockerfile": dockerfile}
    body |= {"os_family": "alpine", "os_version": "3", **values}
    return await h.client.post("/v1/dockerfile-builds", headers=HUMAN, json=body)


async def sizes(h):
    async with h.factory() as session:
        return {row.job_id: row for row in await session.scalars(select(PalimpsestHubImageJobSize))}


async def demand(h):
    response = await h.client.get("/v1/image-worker/demand", headers=WORKER)
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    return response.json()


@pytest.mark.parametrize(
    "dockerfile,expected",
    [
        ("FROM alpine:3\nRUN apk add git\nCOPY . /src\nADD --chown=1:1 rootfs.tar /", ["alpine:3"]),
        ("# syntax=docker/dockerfile:1\nFROM alpine AS base\nFROM base\nFROM scratch", ["alpine"]),
        ("FROM alpine AS a\nFROM ubuntu\nCOPY --from=a /x /x\nCOPY --from=0 /y /y", ["alpine", "ubuntu"]),
        ("FROM --platform=linux/amd64 alpine", ["alpine"]),
        ("FROM scratch\nCOPY . /", []),
        # Everything below can bring in data that no manifest lookup covers.
        ("FROM alpine\nCOPY --from=ubuntu:24.04 / /", None),
        ("FROM alpine\nCOPY --from=0 / /", None),
        ("FROM alpine\nCOPY --from=$STAGE / /", None),
        ("FROM alpine\nRUN --mount=type=cache,target=/c true", None),
        ("FROM alpine\nRUN --network=none --mount=type=bind,from=ubuntu,target=/u true", None),
        ("FROM alpine\nADD https://example.test/x.tar /", None),
        ('FROM alpine\nADD ["https://example.test/x.tar", "/"]', None),
        ("FROM alpine\nADD git@example.test:a/b.git /", None),
        ("FROM alpine\nADD github.com/a/b.git#main /", None),
        ("ARG U\nFROM alpine\nADD $U /", None),
        ("FROM alpine\nadd ht\\\ntps://example.test/x /", None),
        ("FROM alpine\nONBUILD ADD https://example.test/x /", None),
        ("ARG BASE=alpine\nFROM $BASE", None),
        ("ARG BASE\nFROM ${BASE:-alpine}", None),
        ("FROM --platform=$BUILDPLATFORM alpine", None),
        ("FROM --platform=linux/arm64 alpine", None),
        ("FROM alpine AS a\nFROM ubuntu AS a", None),
        ("# escape=`\nFROM alpine", None),
        ("FROM alpine\nRUN <<EOF\ntrue\nEOF", None),
        ("RUN true", None),
        ("\n".join(f"FROM alpine:{n}" for n in range(9)), None),
    ],
)
def test_only_fully_measured_dockerfiles_have_references(dockerfile, expected):
    assert build_size.image_references(dockerfile, "linux/amd64", "none") == expected


def test_run_with_a_network_is_not_measured():
    networked = "FROM alpine\nRUN pip install torch"
    assert build_size.image_references(networked, "linux/amd64", "default") is None
    offline = "FROM alpine\nRUN --network=none true"
    assert build_size.image_references(offline, "linux/amd64", "default") == ["alpine"]


@pytest.mark.parametrize(
    "requested,measured,expected",
    [
        ("auto", "small", "small"),
        ("auto", "large", "large"),
        ("auto", "unmeasured", "large"),
        ("auto", "unknown", "large"),
        ("small", "small", "small"),
        ("small", "large", "large"),  # A hint only ever raises the class.
        ("small", "unmeasured", "large"),
        ("small", "unknown", "large"),
        ("large", "unmeasured", "large"),
        ("large", "small", "large"),
    ],
)
def test_effective_class(requested, measured, expected):
    assert build_size.effective(requested, measured) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "lookup,context,expected",
    [
        (99, 0, "small"),
        (100, 0, "large"),
        (60, 40, "large"),
        (59, 40, "small"),
        (0, 100, "large"),
        (None, 0, "unknown"),
    ],
)
async def test_measured_size_includes_the_context(images, monkeypatch, lookup, context, expected):
    images.settings.palimpsest_hub_build_large_threshold_bytes = 100

    async def answer(request):
        assert request == {
            "images": [("registry-1.docker.io", "library/alpine", "3")],
            "platform": "linux/amd64",
            "enough": 100 - context,
        }
        return lookup

    monkeypatch.setattr(build_size, "_lookup", answer)
    payload = {"dockerfile": "FROM alpine:3", "platform": "linux/amd64"}
    normalize = service.normalize_registry_reference
    assert await build_size.classify("dockerfile", payload, context, images.settings, normalize) == expected


@pytest.mark.asyncio
async def test_disabled_scheduling_is_the_previous_behaviour(images):
    # The `images` fixture fails the test on any lookup; a dropped table proves that nothing touches it either.
    async with images.factory() as session, session.begin():
        await session.execute(text("DROP TABLE palimpsest_hub_image_job_sizes"))
    request_id = str(uuid4())
    job = (await enqueue(images, request_id=request_id)).json()
    assert "build_size_class" not in job
    assert (await enqueue(images, request_id=request_id)).json() == job
    assert (await images.client.get("/v1/image-jobs", headers=HUMAN)).json() == [job]
    for refused in (await enqueue(images, build_size="small"), await enqueue(images, unheard_of=1)):
        assert (refused.status_code, refused.json()) == (422, {"detail": "invalid image job descriptor"})
    totals = await demand(images)
    assert totals["capacity_scheduling"] is False
    assert (totals["queued_small"], totals["queued_large"]) == (0, 1)
    # The previous Hub ignored the capacity header.
    granted = await images.client.post("/v1/image-worker/claim", headers={**claim_headers(), **SMALL_WORKER})
    assert granted.status_code == 202 and granted.json()["id"] == job["id"]
    async with images.factory() as session:
        row = await session.get(PalimpsestHubImageJob, job["id"])
    assert row.request_digest == service.compute_config_digest({"kind": "registry", **row.request_json})
    assert set(row.request_json) == {
        *("request_id", "name", "reference", "platform", "os_family", "os_version", "metadata", "visibility"),
        *("source_policy", "source_policy_digest"),
    }


@pytest.mark.asyncio
async def test_size_and_hint_stay_out_of_the_request(scheduling):
    h = scheduling
    request_id = str(uuid4())
    job = (await enqueue(h, request_id=request_id, build_size="small")).json()
    assert job["build_size_class"] == "small" and len(h.lookups) == 1
    async with h.factory() as session:
        row = await session.get(PalimpsestHubImageJob, job["id"])
    assert not any("size" in key for key in row.request_json)
    assert row.request_digest == service.compute_config_digest({"kind": "registry", **row.request_json})
    # The hint is advice, not identity, and a replay never contacts the registry.
    for hint in ({}, {"build_size": "auto"}, {"build_size": "small"}):
        assert (await enqueue(h, request_id=request_id, **hint)).json() == job
    assert len(h.lookups) == 1
    assert (await enqueue(h, build_size="huge")).status_code == 422


@pytest.mark.asyncio
async def test_lookup_runs_after_every_admission_check_and_outside_the_locks(scheduling, monkeypatch):
    h = scheduling
    refused = await build(h, "FROM alpine:3", context_digest="sha256:" + "0" * 64)
    assert refused.status_code == 404 and not h.lookups

    async def during(kind, payload, context_bytes, settings, normalize):
        async with asyncio.timeout(5), service.locked_jobs() as session:
            assert await session.scalar(select(PalimpsestHubImageJob.status)) == "queued"
        raise RuntimeError("classification is broken")

    with monkeypatch.context() as patch:
        patch.setattr(build_size, "classify", during)
        assert (await enqueue(h)).json()["build_size_class"] == "unknown"
    for _ in range(3):
        assert (await enqueue(h)).status_code == 202
    h.lookups.clear()
    assert (await enqueue(h)).status_code == 429 and not h.lookups

    async def revoked(_):
        raise HTTPException(status_code=403)

    monkeypatch.setattr(service, "fresh_writer", revoked)
    assert (await enqueue(h, headers={**HUMAN, "X-Project": "beta"})).status_code == 403 and not h.lookups


@pytest.mark.asyncio
async def test_uploaded_context_counts(scheduling):
    h = scheduling
    payload = context_tar()
    h.settings.palimpsest_hub_build_large_threshold_bytes = len(payload) + 10
    headers = {**HUMAN, "Content-Type": "application/x-tar", "X-Content-SHA256": digest(payload)}
    assert (await h.client.post("/v1/build-contexts", content=payload, headers=headers)).status_code == 201
    job = (await build(h, "FROM alpine:3\nCOPY . /", context_digest=digest(payload))).json()
    assert job["build_size_class"] == "large" and h.lookups[0]["enough"] == 10
    h.size = 9
    job = (await build(h, "FROM alpine:3\nCOPY . /", context_digest=digest(payload))).json()
    assert job["build_size_class"] == "small"


@pytest.mark.asyncio
async def test_capacity_demand_and_recovery(scheduling):
    h = scheduling
    h.size = 1024**3
    large = (await enqueue(h, build_size="small")).json()
    assert large["build_size_class"] == "large", "a hint must not override the measured size"
    channel = str(uuid4())
    assert (await h.client.get("/v1/image-worker/demand")).status_code == 401
    held_back = await h.client.post("/v1/image-worker/claim", headers={**claim_headers(channel), **SMALL_WORKER})
    assert held_back.status_code == 204
    h.size = 10
    small = (await enqueue(h)).json()
    assert await demand(h) == {
        "capacity_scheduling": True,
        "queued_small": 1,
        "queued_large": 1,
        "running": 0,
        "oldest_queued_large_seconds": 0,
        "latest_finished_large_seconds": None,
    }
    old_worker = claim_headers(channel, 2)
    granted = (await h.client.post("/v1/image-worker/claim", headers=old_worker)).json()
    assert granted["id"] == large["id"]
    downgraded = {**old_worker, **SMALL_WORKER}
    assert (await h.client.post("/v1/image-worker/claim", headers=downgraded)).json() == granted
    assert (await h.client.get("/v1/image-worker/claim", headers=downgraded)).json()["claim"] == {
        "id": granted["id"],
        "lease": granted["lease"],
    }
    assert (await demand(h))["running"] == 1
    async with h.factory() as session, session.begin():
        row = await session.get(PalimpsestHubImageJob, large["id"])
        row.lease_expires_at = datetime.now(UTC) - timedelta(seconds=1)
    next_claim = await h.client.post("/v1/image-worker/claim", headers={**claim_headers(channel, 3), **SMALL_WORKER})
    assert next_claim.status_code == 202 and next_claim.json()["id"] == small["id"]


@pytest.mark.asyncio
async def test_failed_lookup_is_unknown_and_measured_again_until_the_job_starts(scheduling):
    h = scheduling
    h.size = None
    job = (await enqueue(h)).json()
    legacy = (await enqueue(h)).json()
    async with h.factory() as session, session.begin():  # As admitted by a Hub without scheduling.
        await session.delete(await session.get(PalimpsestHubImageJobSize, legacy["id"]))
    assert job["build_size_class"] == "unknown"
    h.size, h.lookups[:] = 10, []
    totals = await demand(h)
    assert (totals["queued_small"], totals["queued_large"], len(h.lookups)) == (1, 1, 1), "retry only after a while"
    async with h.factory() as session, session.begin():
        row = await session.get(PalimpsestHubImageJobSize, job["id"])
        row.checked_at = datetime.now(UTC) - timedelta(seconds=service.REMEASURE_SECONDS + 1)
    assert (await demand(h))["queued_small"] == 2
    assert (await h.client.get("/v1/image-jobs/" + job["id"], headers=HUMAN)).json()["build_size_class"] == "small"
    h.lookups.clear()
    assert (await demand(h))["queued_small"] == 2 and not h.lookups
    # A job that has started keeps the class it was claimed with.
    claimed = await h.client.post("/v1/image-worker/claim", headers={**claim_headers(), **SMALL_WORKER})
    h.size = 1024**3
    await service.measure_size(claimed.json()["id"])
    assert (await sizes(h))[claimed.json()["id"]].size_class == "small" and not h.lookups


@pytest.mark.asyncio
async def test_unmeasurable_and_recipe_jobs_are_large(scheduling):
    h = scheduling
    job = (await build(h, "FROM alpine\nRUN --mount=type=cache,target=/c true")).json()
    assert job["build_size_class"] == "large" and not h.lookups
    hinted = (await build(h, "FROM alpine\nRUN --mount=type=cache,target=/c true", build_size="small")).json()
    assert hinted["build_size_class"] == "large", "nobody measured that it is small"
    held_back = await h.client.post("/v1/image-worker/claim", headers={**claim_headers(), **SMALL_WORKER})
    assert held_back.status_code == 204
    recipe = {"id": str(uuid4()), "status": "queued", "created_at": datetime.now(UTC)}
    for column in PalimpsestHubBuild.__table__.columns:
        if not column.nullable and column.name not in recipe:
            kind = column.type.python_type
            recipe[column.name] = "x" if kind is str else kind()
    async with h.factory() as session, session.begin():
        await session.execute(PalimpsestHubBuild.__table__.insert(), [recipe])
    totals = await demand(h)
    assert (totals["queued_small"], totals["queued_large"], h.lookups) == (0, 3, [])


@pytest.fixture
def child(tmp_path, monkeypatch):
    def use(source):
        script = tmp_path / "child.py"
        script.write_text(source)
        monkeypatch.setattr(registry_size, "__file__", str(script))

    return use


REQUEST = {"images": [["127.0.0.1:1", "a", "b"]], "platform": "linux/amd64", "enough": 1}


@pytest.mark.asyncio
async def test_lookup_process_is_killed_shortly_after_its_budget(child, monkeypatch, tmp_path):
    monkeypatch.setattr(build_size, "LOOKUP_SECONDS", 1.5)
    monkeypatch.setattr(build_size, "KILL_SECONDS", 0.2)
    pid = tmp_path / "pid"
    child(f"import os, time\nopen({str(pid)!r}, 'w').write(str(os.getpid()))\ntime.sleep(60)")
    began = time.monotonic()
    first, second = (asyncio.create_task(build_size._lookup(REQUEST)) for _ in range(2))
    await asyncio.sleep(0)
    assert await build_size._lookup(REQUEST) is None and time.monotonic() - began < 1, "a third lookup must not wait"
    assert await first is None and await second is None
    assert time.monotonic() - began < 10 and build_size._active == 0
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    cancelled = asyncio.create_task(build_size._lookup(REQUEST))
    await asyncio.sleep(0.2)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    assert build_size._active == 0


@pytest.mark.asyncio
async def test_lookup_process_gets_the_request_but_no_hub_environment(child, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "mysql://secret")
    child("import json, os, sys\nassert 'DATABASE_URL' not in os.environ\nprint(json.load(sys.stdin)['enough'])")
    assert await build_size._lookup(REQUEST) == 1
    child("print('not a number')")
    assert await build_size._lookup(REQUEST) is None
    child("raise SystemExit(1)")
    assert await build_size._lookup(REQUEST) is None


def test_lookup_process_ends_itself_while_blocked():
    """The timer must work without the Hub: here nothing ever sends the request."""
    began = time.monotonic()
    process = subprocess.Popen([sys.executable, "-I", registry_size.__file__, "0.5"], stdin=subprocess.PIPE)
    try:
        assert process.wait(timeout=20) < 0 and time.monotonic() - began < 10
    finally:
        process.stdin.close()


class Response(dict):
    def __init__(self, status=200, body=b"", **headers):
        super().__init__({key.replace("_", "-"): value for key, value in headers.items()})
        self.status, self.body = status, body


class Registry(registry_size.Registry):
    def __init__(self, answers):
        self.answers, self.requests, self.tokens = answers, [], {}

    def get(self, host, path, headers):
        self.requests.append((host, path, headers.get("Authorization")))
        answer = self.answers[host + path.split("?")[0]]
        if host == "registry-1.docker.io" and "Authorization" not in headers:
            answer = Response(401, WWW_Authenticate='Bearer realm="https://auth.docker.io/token",service="r"')
        return answer.status, answer, answer.body


def document(value):
    return json.dumps(value).encode()


def test_registry_sizes_with_a_pull_token_and_one_platform():
    kinds = registry_size.INDEXES[1], registry_size.MANIFESTS[1]
    layers = [{"size": 7, "digest": "x"}, {"size": 5, "digest": "y"}]
    child = document({"schemaVersion": 2, "mediaType": kinds[1], "layers": layers})
    platforms = [("linux", "arm64", "sha256:" + "0" * 64), ("linux", "amd64", digest(child))]
    index = document(
        {
            "schemaVersion": 2,
            "manifests": [{"digest": d, "platform": {"os": o, "architecture": a}} for o, a, d in platforms],
        }
    )
    hub = "registry-1.docker.io/v2/library/alpine/manifests/"
    answers = {
        "auth.docker.io/token": Response(body=document({"token": "pull"})),
        hub + "3": Response(body=index, Content_Type=kinds[0]),
        hub + digest(child): Response(body=child),
        "ghcr.io/v2/a/b/manifests/1": Response(body=child),
    }
    registry = Registry(answers)
    request = {"platform": "linux/amd64", "enough": 1000}
    request["images"] = [["registry-1.docker.io", "library/alpine", "3"], ["ghcr.io", "a/b", "1"]]
    assert registry_size.total(request, registry) == 24
    assert registry.requests[1][:2] == (
        "auth.docker.io",
        "/token?service=r&scope=repository%3Alibrary%2Falpine%3Apull",
    )
    assert [item[2] for item in registry.requests] == [None, None, "Bearer pull", "Bearer pull", None]
    registry.requests.clear()
    assert registry_size.total({**request, "enough": 12}, registry) == 12, "stop once the job is large"
    assert all(item[0] != "ghcr.io" for item in registry.requests)
    answers[hub + digest(child)] = Response(body=child + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        registry_size.total(request, registry)


@pytest.mark.parametrize("realm", ["http://ghcr.io/token", "https://169.254.169.254/token", "https://evil.test/token"])
def test_registry_cannot_send_the_token_request_elsewhere(realm):
    registry = Registry({})
    with pytest.raises(ValueError):
        registry.token("ghcr.io", "a/b", f'Bearer realm="{realm}"')
    assert not registry.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("source_has_table", [False, True])
async def test_bootstrap_adds_the_table_and_offline_copy_keeps_it(tmp_path, monkeypatch, source_has_table):
    from sqlalchemy.ext.asyncio import create_async_engine

    from palimpsest_hub import database
    from palimpsest_hub.migrate import migrate

    urls = [f"sqlite+aiosqlite:///{tmp_path / name}" for name in ("source.sqlite", "destination.sqlite")]
    row = {"job_id": str(uuid4()), "requested": "auto", "measured": "small", "size_class": "small"}
    table = PalimpsestHubImageJobSize.__table__
    for url in urls:
        engine = create_async_engine(url)
        monkeypatch.setattr(database, "_engine", engine)
        await database.create_schema()
        async with engine.begin() as connection:
            if url == urls[0]:
                await connection.execute(table.insert(), [row | {"checked_at": datetime.now(UTC)}])
                if not source_has_table:  # The schema of the previous Hub.
                    await connection.execute(text(f"DROP TABLE {table.name}"))
        if url == urls[0] and not source_has_table:
            before = await schema(engine)
            await database.create_schema()
            after = await schema(engine)
            assert after.pop(table.name) and after == before, "bootstrap may only add the new table"
            async with engine.begin() as connection:
                await connection.execute(text(f"DROP TABLE {table.name}"))
        await engine.dispose()
    copied = await migrate(*urls)
    assert copied[table.name] == int(source_has_table)
    engine = create_async_engine(urls[1])
    async with engine.connect() as connection:
        rows = [dict(item) for item in (await connection.execute(select(table))).mappings()]
    await engine.dispose()
    assert [{key: item[key] for key in row} for item in rows] == ([row] if source_has_table else [])


async def schema(engine):
    async with engine.connect() as connection:
        rows = await connection.execute(text("SELECT name, sql FROM sqlite_master WHERE type = 'table'"))
        return dict(rows.all())
