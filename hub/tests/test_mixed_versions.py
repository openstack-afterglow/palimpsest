"""The Hub before build-size scheduling and this one, sharing one queue as during a rollout or rollback.

Each version runs in its own process against the same database and blob store. The previous version is
exported from Git; a checkout without that commit skips the two-process tests. The request-JSON contract
they rest on is also pinned without Git in test_build_size.py.
"""

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import tarfile
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

ROOT = Path(__file__).resolve().parents[2]
PREVIOUS = "d603d59"
KEY = "disposable-image-worker-key-01234567890123456789"
WORKER = {"X-Palimpsest-Build-Worker-Key": KEY}


def serve(database, cas, scheduling):
    """Child process: answer one JSON request per line with the imported Hub version."""
    import httpx
    from fastapi import FastAPI
    from palimpsest_local.image_source_policy import ImageSourcePolicy, ImageSourceRule
    from pydantic import SecretStr

    from palimpsest_hub import database as hub_database
    from palimpsest_hub.api import builds, hub, image_jobs
    from palimpsest_hub.rate_limit import limiter
    from palimpsest_hub.services import image_jobs as service
    from palimpsest_hub.services import published_images as publications
    from palimpsest_hub.services.hub_store import LocalPathBlobStore

    policy = ImageSourcePolicy((ImageSourceRule("docker.io", "library", "alpine"),))
    settings = SimpleNamespace(
        palimpsest_hub_build_worker_key=SecretStr(KEY),
        palimpsest_hub_build_timeout_seconds=600,
        palimpsest_hub_max_blob_bytes=1024 * 1024,
        palimpsest_hub_registry_hosts=("docker.io", "registry-1.docker.io"),
        palimpsest_hub_image_source_policy=policy.to_dict(),
        palimpsest_hub_package_public_origin="https://hub.example.test",
        palimpsest_hub_build_capacity_scheduling=scheduling,
        palimpsest_hub_image_run_network="none",
        palimpsest_hub_build_large_threshold_bytes=1024**3,
    )
    store = LocalPathBlobStore(Path(cas))
    for module in (hub, builds, image_jobs, service, publications):
        module.get_settings = lambda: settings
    hub.get_blob_store = lambda: store
    hub.get_session_factory = hub_database.get_session_factory
    if hasattr(service, "build_size"):

        async def measured(*_):
            return "small"

        service.build_size.classify = measured

    async def person():
        return {"project_id": "alpha", "user_id": "caller", "token": "person", "package_actions": set()}

    async def fresh(_):
        return None

    service.fresh_writer = fresh
    limiter.enabled = False
    app = FastAPI()
    app.state.limiter = limiter
    app.include_router(image_jobs.router, prefix="/v1")
    app.dependency_overrides[hub._legacy_writer] = person
    app.dependency_overrides[hub._legacy_inventory] = person

    async def loop():
        hub_database.init_db(
            f"sqlite+aiosqlite:///{database}",
            pool_size=2,
            max_overflow=2,
            connect_timeout=5,
            read_timeout=5,
            pool_timeout=5,
            unhealthy_seconds=5,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://hub.test") as client:
            for line in iter(sys.stdin.readline, ""):
                request = json.loads(line)
                if request == "bootstrap":
                    await hub_database.create_schema()
                    print("{}", flush=True)
                    continue
                response = await client.request(
                    request["method"],
                    request["url"],
                    headers=request["headers"],
                    content=bytes.fromhex(request["body"]) if "body" in request else None,
                    json=request.get("json"),
                )
                value = response.json() if response.content else None
                print(json.dumps({"status": response.status_code, "json": value, "service": service.__file__}))
                sys.stdout.flush()
        await hub_database.close_db()

    asyncio.run(loop())


if __name__ == "__main__":
    serve(sys.argv[1], sys.argv[2], sys.argv[3] == "on")
    sys.exit()


@pytest.fixture(scope="module")
def previous_source(tmp_path_factory):
    archive = subprocess.run(
        ["git", "archive", "--format=tar", PREVIOUS, "hub/src", "src"], cwd=ROOT, capture_output=True
    )
    if archive.returncode:
        pytest.skip(f"commit {PREVIOUS} is not in this checkout")
    target = tmp_path_factory.mktemp("previous")
    with tarfile.open(fileobj=BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")
    return target


class Hub:
    def __init__(self, source, tmp_path, scheduling=False):
        self.source = source
        self.process = subprocess.Popen(
            [sys.executable, __file__, tmp_path / "hub.sqlite", tmp_path / "cas", "on" if scheduling else "off"],
            env={**os.environ, "PYTHONPATH": f"{source}/hub/src:{source}/src", "PYTHONDONTWRITEBYTECODE": "1"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )

    def send(self, request):
        self.process.stdin.write(json.dumps(request) + "\n")
        self.process.stdin.flush()
        return json.loads(self.process.stdout.readline())

    def call(self, method, url, headers=None, **values):
        answer = self.send({"method": method, "url": "/v1" + url, "headers": headers or {}, **values})
        assert Path(answer["service"]).is_relative_to(self.source), "the wrong Hub version was imported"
        return answer["status"], answer["json"]

    def admit(self, request_id, **values):
        body = {"request_id": request_id, "name": "image", "reference": "alpine:3"}
        body |= {"os_family": "alpine", "os_version": "3", **values}
        return self.call("POST", "/registry-imports", json=body)

    def claim(self, channel, sequence=1, **headers):
        identity = {"X-Palimpsest-Worker-Channel": channel, "X-Palimpsest-Claim-Sequence": str(sequence)}
        return self.call("POST", "/image-worker/claim", {**WORKER, **identity, **headers})

    def close(self):
        self.process.stdin.close()
        self.process.wait(timeout=20)


@pytest.fixture
def hubs(previous_source, tmp_path):
    started = []

    def start(version, **options):
        started.append(Hub(previous_source if version == "previous" else ROOT, tmp_path, **options))
        return started[-1]

    yield start
    for hub in started:
        hub.close()


def descriptor(job, payload):
    from palimpsest_local.image_manifest import manifest_from_result

    def digest(value):
        return "sha256:" + hashlib.sha256(value).hexdigest()

    value = {
        "layers": [{"digest": digest(payload), "size_bytes": len(payload)}],
        "source": {f"{name}_digest": digest(name.encode()) for name in ("root", "manifest", "config")},
        "runtime": {"entrypoint": ["/bin/sh"], "cmd": [], "env": [], "working_dir": "/", "user": ""},
    }
    value["manifest"] = manifest_from_result(value, os_family="alpine", os_version="3", source_kind="registry")
    value["manifest"]["source"]["metadata"] = {key: job[key] for key in ("source_policy", "source_policy_digest")}
    return value


def finish(hub, job):
    payload = b"hsqs" + job["id"].encode()
    lease = {**WORKER, "X-Palimpsest-Build-Lease": job["lease"]}
    result = descriptor(job, payload)
    url = f"/image-worker/jobs/{job['id']}"
    headers = {**lease, "Content-Length": str(len(payload))}
    assert hub.call("POST", url + "/publication-intent", lease, json=result)[0] == 200
    staged = hub.call("PUT", f"{url}/outputs/{result['layers'][0]['digest']}", headers, body=payload.hex())
    assert staged[0] == 200, staged
    return hub.call("POST", url + "/complete", lease, json=result)


@pytest.mark.parametrize("scheduling,size", [(False, {}), (True, {}), (True, {"build_size": "small"})])
@pytest.mark.parametrize("admits,claims", [("current", "previous"), ("previous", "current")])
def test_either_version_finishes_what_the_other_admitted(hubs, admits, claims, scheduling, size):
    hub = {"current": hubs("current", scheduling=scheduling), "previous": hubs("previous")}
    # The rollout order: the new schema first, then replicas of both versions.
    hub["current"].send("bootstrap")
    request_id, channel = str(uuid4()), str(uuid4())
    status, admitted = hub[admits].admit(request_id, **(size if admits == "current" else {}))
    assert status == 202, admitted
    status, replayed = hub[claims].admit(request_id)
    assert (status, replayed["id"]) == (202, admitted["id"])
    status, job = hub[claims].claim(channel)
    assert status == 202, "the other version refused a valid job"
    assert job["id"] == admitted["id"] and not any("size" in key for key in job["request"])
    # The admitting version settles a lost claim response and publishes the result.
    assert hub[admits].claim(channel) == (202, job)
    status, done = finish(hub[admits], job)
    assert status == 200 and done["status"] == "complete", done


def test_rollback_and_roll_forward_keep_the_queue(hubs):
    current = hubs("current", scheduling=True)
    current.send("bootstrap")
    first, second, third = (str(uuid4()) for _ in range(3))
    assert current.admit(first, build_size="small")[0] == current.admit(second)[0] == 202
    previous = hubs("previous")
    previous.send("bootstrap")  # The previous bootstrap accepts, and leaves, the additional table.
    channel = str(uuid4())
    status, job = previous.claim(channel)
    assert status == 202 and job["request"]["reference"] == "docker.io/library/alpine:3"
    assert finish(previous, job)[1]["status"] == "complete"
    assert previous.call("DELETE", f"/image-jobs/{job['id']}")[0] == 204
    assert previous.admit(third)[0] == 202
    current.send("bootstrap")
    small = {"X-Palimpsest-Worker-Capacity": "small"}
    status, job = current.claim(channel, 2, **small)
    assert status == 202 and finish(current, job)[1]["status"] == "complete"
    # Admitted by the previous Hub: never measured, so not for a small worker, but for any other.
    assert current.claim(channel, 3, **small)[0] == 204
    assert current.claim(channel, 4)[0] == 202


def test_default_configuration_works_on_the_previous_schema(hubs, tmp_path):
    import sqlite3

    hubs("previous").send("bootstrap")
    current = hubs("current")
    assert current.admit(str(uuid4()))[0] == 202
    status, job = current.claim(str(uuid4()))
    assert status == 202 and finish(current, job)[1]["status"] == "complete"
    assert current.call("GET", "/image-worker/demand", WORKER)[1]["capacity_scheduling"] is False
    assert current.call("GET", "/image-jobs")[0] == 200
    assert current.call("DELETE", f"/image-jobs/{job['id']}")[0] == 204
    with sqlite3.connect(tmp_path / "hub.sqlite") as connection:
        assert not connection.execute("SELECT 1 FROM sqlite_master WHERE name LIKE '%job_sizes'").fetchall()


def test_default_rows_are_byte_identical_to_the_previous_hub(hubs, tmp_path):
    import sqlite3

    current, previous = hubs("current"), hubs("previous")
    current.send("bootstrap")
    dockerfile = {"request_id": "", "name": "built", "dockerfile": "FROM alpine:3\nRUN true", "os_family": "alpine"}
    dockerfile |= {"os_version": "3", "build_args": {"A": "1"}, "metadata": {"b": 1, "a": 2}}
    for hub in (previous, current):
        for url, body in (
            ("/registry-imports", {"name": "image", "reference": "alpine:3", "os_family": "alpine", "os_version": "3"}),
            ("/dockerfile-builds", dockerfile),
        ):
            request = body | {"request_id": str(uuid4())}
            assert hub.call("POST", url, json=request)[0] == 202
    with sqlite3.connect(tmp_path / "hub.sqlite") as connection:
        connection.row_factory = sqlite3.Row
        rows = [dict(row) for row in connection.execute("SELECT * FROM palimpsest_hub_image_jobs ORDER BY rowid")]
        sizes = connection.execute("SELECT count(*) FROM palimpsest_hub_image_job_sizes").fetchone()
    assert sizes[0] == 0, "the default configuration must not write scheduling rows"
    volatile = ("id", "created_at", "request_digest")
    for old, new in zip(rows[:2], rows[2:], strict=True):
        assert old["request_json"].replace(old["request_id"], new["request_id"]) == new["request_json"]
        for row in (old, new):
            payload = json.loads(row["request_json"])
            canonical = json.dumps({"kind": row["kind"], **payload}, sort_keys=True, separators=(",", ":"))
            assert row["request_digest"] == "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()
        drop = (*volatile, "request_id", "request_json")
        assert {k: v for k, v in old.items() if k not in drop} == {k: v for k, v in new.items() if k not in drop}
