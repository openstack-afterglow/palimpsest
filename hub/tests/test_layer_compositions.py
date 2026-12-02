"""Exercise real Hub routes, SQL, and stored SquashFS with fake native effects."""

from contextlib import asynccontextmanager
from time import monotonic, time
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from test_image_jobs import HUMAN, digest, publication_manifest, publish_manifest, upload_publication_payload
from test_image_jobs import images as images_fixture  # noqa: F401 — imported pytest fixture
from test_migration_squashfs import _Image

from palimpsest_hub.api import hub as hub_api
from palimpsest_hub.api import layer_compositions as api
from palimpsest_hub.api import native_instances as native_api
from palimpsest_hub.api import published_images as publication_api
from palimpsest_hub.api.hub import _legacy_writer
from palimpsest_hub.auth import get_os_conn
from palimpsest_hub.image_models import PalimpsestHubPublishedImage
from palimpsest_hub.migration_models import CompositionAudit, CompositionRecord, ImageOrigin, MigrationInspection
from palimpsest_hub.native_models import PalimpsestNativeInstance
from palimpsest_hub.services import image_quota, inspection_slots, instances, migration_inspection, migration_payloads
from palimpsest_hub.services import layer_compositions as service
from palimpsest_hub.services import native_instances as native
from palimpsest_hub.services import published_images as publications

ACTIONS = {
    "packages:read",
    "packages:inventory",
    "packages:write",
    "images:composition_read",
    "images:composition_create",
}
ACTOR = {"project_id": "alpha", "user_id": "caller", "package_actions": ACTIONS}
CHECK = "/v1/layer-compositions/check"
CREATE = "/v1/layer-compositions"
NATIVE = "/v1/native-instances"
WRONG = "sha256:" + "a" * 64


@pytest.mark.parametrize("mode", ["composition-root", "composition-entries"])
@pytest.mark.parametrize(
    "patch",
    [
        {"ordered": []},
        {"ordered": WRONG},
        {"ordered": [None]},
        {"ordered": ["sha256:" + "A" * 64]},
        {"ordered": [WRONG + "\n"]},
        {"base_layers": []},
        {"base_layers": ["invalid"]},
        {"base": {}},
        {"records": {WRONG: []}},
        {"audiences": [None]},
    ],
)
def test_composition_worker_validates_before_inspecting_payloads(tmp_path, monkeypatch, mode, patch):
    audience = {"visibility": "public", "owner": None, "project": None}
    spec = {
        "base": {
            "digest": WRONG,
            "arch": "linux/amd64",
            "os_family": "ubuntu",
            "os_release": "24.04",
            "audience": audience,
        },
        "base_layers": [WRONG],
        "ordered": [WRONG],
        "records": {},
        "audiences": [audience],
        **patch,
    }

    def unexpected_inspection(*args):
        pytest.fail("worker inspected a payload before validating the spec")

    monkeypatch.setattr(migration_inspection, "inspect_root", unexpected_inspection)
    monkeypatch.setattr(migration_inspection, "inspect_layer", unexpected_inspection)
    with pytest.raises(migration_inspection.InspectionRefused, match="Invalid composition inspection spec"):
        migration_inspection._worker(tmp_path, mode, spec)


def test_inspection_worker_refuses_unknown_mode(tmp_path):
    with pytest.raises(migration_inspection.InspectionRefused):
        migration_inspection._run(tmp_path, {}, "unknown", monotonic() + 10)


@pytest.fixture
async def composition(images_fixture, monkeypatch):  # noqa: F811 — pytest resolves the imported fixture by name
    h = images_fixture
    app = h.client._transport.app
    app.include_router(api.router, prefix="/v1")
    app.include_router(native_api.router, prefix="/v1")
    original = app.dependency_overrides[publication_api.image_graph_reader]

    async def identify(request: api.Request):
        actor = await original(request)
        actor["package_actions"] = ACTIONS - set(request.headers.get("X-Remove-Action", "").split(","))
        if request.headers.get("X-Key"):
            actor.update(
                actor_type="image-key", key_id="a" * 32, image_actions={"images:publish"}, composition_actions=ACTIONS
            )
        return actor

    async def recheck(actor, *, write=False):
        api._authorize(actor, write=write)

    async def source(factory, store, settings, actor, conn, profile, request, **kwargs):
        return await publications.resolve_image(factory, request["image_id"], actor), WRONG

    h.scheduled = []
    app.dependency_overrides.update(
        {
            publication_api.image_graph_reader: identify,
            publication_api.image_inventory: identify,
            publication_api.image_writer: identify,
            _legacy_writer: identify,
            get_os_conn: object,
        }
    )
    monkeypatch.setattr(api, "_recheck", recheck)
    monkeypatch.setattr(native_api, "get_settings", lambda: h.settings)
    monkeypatch.setattr(native, "_scope", lambda actor, conn, profile: None)
    monkeypatch.setattr(native, "_profile", lambda *_: {"fixture": "native"})
    monkeypatch.setattr(native, "_environment", lambda *_: WRONG)
    monkeypatch.setattr(native, "_admit_source", source)
    monkeypatch.setattr(native, "_verify_resume", lambda *_: None)
    monkeypatch.setattr(native, "_schedule", lambda *args, **kwargs: h.scheduled.append(kwargs))
    h.settings.palimpsest_hub_migration_max_input_bytes = 1024**2
    monkeypatch.setattr(service, "get_settings", lambda: h.settings)
    async with h.factory() as session:
        await image_quota.assign_tier(session, "user", "caller", "paid", "test-admin")
        await image_quota.assign_tier(session, "project", "alpha", "paid", "test-admin")
        await session.commit()
    return h


def squash(path, entries, marker):
    machine = _Image(path)
    tree = {}
    for entry in entries:
        *parents, leaf = entry.split("/")
        branch = tree
        for parent in parents:
            branch = branch.setdefault(parent, {})
        branch[leaf] = b"" if leaf.startswith(".wh.") else marker

    def directory(branch):
        return machine.directory(
            [
                (name.encode(), directory(value) if isinstance(value, dict) else machine.file(value))
                for name, value in sorted(branch.items())
            ]
        )

    root, _, _ = directory(tree)
    return machine.finish(root).read_bytes()


async def publish(h, payload, name, *, visibility="private", release="22.04", platform="linux/amd64"):
    assert (await upload_publication_payload(h, payload)).status_code == 200
    manifest = publication_manifest(payload)
    manifest.update(os_family="ubuntu", os_version=release, platform=platform, source={"kind": "local"})
    manifest["layers"] = [{"digest": digest(payload), "size_bytes": len(payload)}]
    result = await publish_manifest(h, manifest, name=name, visibility=visibility)
    assert result.status_code == 201, result.text
    return result.json()


async def extend(h, base, payload, name, *, visibility="private", headers=HUMAN):
    assert (await upload_publication_payload(h, payload, headers)).status_code == 200
    result = await h.client.post(
        "/v1/published-images/extensions",
        headers=headers,
        json={
            "request_id": str(uuid4()),
            "name": name,
            "base_image_id": base["id"],
            "visibility": visibility,
            "layers": [{"digest": digest(payload), "size_bytes": len(payload)}],
        },
    )
    assert result.status_code == 201, result.text
    return result.json()


def pin(image):
    return {"id": image["id"], "digest": image["manifest_digest"]}


def picks(base, *layers):
    return {
        "base": pin(base),
        "layers": [{**pin(image), "layer_digest": image["nodes"][-1]["digest"]} for image in layers],
    }


async def assess(h, selection, headers=HUMAN):
    result = await h.client.post(CHECK, json=selection, headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


def creation(selection, assessment, *, ack=False, **override):
    return {
        **selection,
        "request_id": str(uuid4()),
        "name": "combined",
        "report_digest": assessment["report_digest"],
        **({"acknowledgement_digest": assessment["acknowledgement_digest"]} if ack else {}),
        **override,
    }


async def publish_combination(h, body, headers=HUMAN):
    return await h.client.post(CREATE, json=body, headers=headers)


@pytest.mark.parametrize("endpoint", [CHECK, CREATE])
async def test_attempt_limit_applies_before_graph_fanout(composition, monkeypatch, endpoint):
    h = composition
    missing = {"id": str(uuid4()), "digest": WRONG}
    selection = {"base": missing, "layers": [{**missing, "layer_digest": WRONG}]}
    body = selection if endpoint == CHECK else creation(selection, {"report_digest": WRONG})
    monkeypatch.setattr(inspection_slots, "_LIMITS", ((120, 4), (12, 2), (1, 1)))
    assert (await h.client.post(endpoint, json=body, headers=HUMAN)).status_code == 404

    async def no_db_fanout(*args):
        pytest.fail("unadmitted composition resolved its input graph")

    monkeypatch.setattr(service, "_inputs", no_db_fanout)
    refused = await h.client.post(endpoint, json=body, headers=HUMAN)
    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "5"


def no_copy(*args, **kwargs):
    pytest.fail("composition attempted to copy publication bytes")


@pytest.mark.parametrize("changed", [False, True])
async def test_destination_hash_precedes_image_mutex_and_stat_rejects_drift(
    composition, tmp_path, monkeypatch, changed
):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu")
    payload = squash(tmp_path / "leaf", ["binary"], b"binary")
    leaf = await extend(h, base, payload, "leaf")
    selection = picks(base, leaf)
    assessment = await assess(h, selection)
    inside = False
    blobs_locked = False
    events = []
    real_mutex = service.sql_mutex
    real_locks = hub_api._locked_blobs
    real_pin = migration_payloads.pin_launch_payloads
    real_recheck = migration_payloads.recheck_launch_payloads
    real_hash = migration_payloads._verify

    def hash_payload(*args, **kwargs):
        assert not inside and not blobs_locked, "publication mutex or blob locks held during payload hashing"
        return real_hash(*args, **kwargs)

    def pin(*args, **kwargs):
        assert not inside and not blobs_locked
        stamps = real_pin(*args, **kwargs)
        events.append("pin")
        return stamps

    def recheck(*args, **kwargs):
        assert inside and blobs_locked
        events.append("stat")
        return real_recheck(*args, **kwargs)

    @asynccontextmanager
    async def mutex(factory, name):
        nonlocal inside
        assert name == publications.IMAGE_MUTEX and events == ["pin"]
        if changed:
            h.store.blob_path(digest(payload)).write_bytes(b"!" * len(payload))
        async with real_mutex(factory, name) as session:
            inside = True
            try:
                yield session
            finally:
                inside = False

    @asynccontextmanager
    async def locks(store, digests):
        nonlocal blobs_locked
        assert events == ["pin"]
        async with real_locks(store, digests):
            blobs_locked = True
            try:
                yield
            finally:
                blobs_locked = False

    monkeypatch.setattr(hub_api, "_locked_blobs", locks)
    monkeypatch.setattr(migration_payloads, "_verify", hash_payload)
    monkeypatch.setattr(migration_payloads, "pin_launch_payloads", pin)
    monkeypatch.setattr(migration_payloads, "recheck_launch_payloads", recheck)
    monkeypatch.setattr(service, "sql_mutex", mutex)
    result = await publish_combination(h, creation(selection, assessment))
    assert events == ["pin", "stat"]
    if changed:
        assert (
            result.status_code == 409
            and result.json()["detail"]["reason"] == "composition-destination-payload-unavailable"
        )
    else:
        assert result.status_code == 201, result.text
    async with h.factory() as session:
        assert await session.scalar(select(func.count()).select_from(CompositionRecord)) == int(not changed)
        assert await session.scalar(select(func.count()).select_from(CompositionAudit)) == int(not changed)


async def test_default_chain_unchanged_and_clean_publication_is_native_admissible(composition, tmp_path, monkeypatch):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu", visibility="public")
    py = await extend(h, base, squash(tmp_path / "py", ["python"], b"py"), "python", visibility="internal")
    torch = await extend(h, py, squash(tmp_path / "torch", ["torch"], b"torch"), "torch", visibility="internal")
    leaf = await extend(h, torch, squash(tmp_path / "leaf", ["vllm"], b"vllm"), "vllm", visibility="internal")
    original = [await publications.resolve_image(h.factory, image["id"], ACTOR) for image in (base, py, torch, leaf)]
    selection = picks(base, py, torch, leaf)
    report = await assess(h, selection)
    assert report["report"]["verdict"] == "clean"
    assert report["report"]["stages"] == {
        "structure": "passed",
        "filesystem": "passed",
        "distribution_abi": "unverified",
        "kernel_device": "unverified",
        "smoke_test": "unverified",
    }
    assert report["acknowledgement_digest"] is None
    monkeypatch.setattr(publications, "_publish_no_replace", no_copy)
    body = creation(selection, report)
    result = await publish_combination(h, body)
    assert result.status_code == 201, result.text
    output = result.json()
    assert output["id"] != leaf["id"] and output["manifest_digest"] != leaf["manifest_digest"]
    assert output["visibility"] == "internal" and output["nodes"] == leaf["nodes"]
    assert output["composition"]["base"] == pin(base)
    assert (await publish_combination(h, body)).json() == output
    assert original == [
        await publications.resolve_image(h.factory, image["id"], ACTOR) for image in (base, py, torch, leaf)
    ]
    detail = f"/v1/published-images/{output['id']}"
    assert (await h.client.get(detail, headers={**HUMAN, "X-User": "other"})).status_code == 200
    assert (await h.client.get(detail, headers={**HUMAN, "X-Project": "other"})).status_code == 404
    result = await h.client.post(
        NATIVE,
        json={
            "request_id": str(uuid4()),
            "image_id": output["id"],
            "name": "composed",
            "profile": "fixture",
            "timeout": 5,
            "command": ["/bin/true"],
        },
        headers=HUMAN,
    )
    assert result.status_code == 202, result.text
    assert result.json()["composition"]["verdict"] == "clean" and len(h.scheduled) == 1
    async with h.factory() as session:
        assert await session.scalar(select(func.count()).select_from(CompositionRecord)) == 1
        assert (await session.get(CompositionRecord, output["id"])).seal["slots"][-1]["ordinal"] == 3
        assert (await session.get(ImageOrigin, output["id"])).base_id == base["id"]
        with pytest.raises(HTTPException, match="native instance lane"):
            await instances._published_layers(session, {"published_image_id": output["id"]}, ACTOR)
        assert (
            await publications.image_reuse_policies(
                session, await session.get(PalimpsestHubPublishedImage, output["id"]), ACTOR, "internal"
            )
            is None
        )


async def test_python_torch_vllm_directory_chain_is_clean(composition, tmp_path):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["usr/bin/python3"], b"ubuntu"), "ubuntu")
    site = "opt/python/lib/python3.12/site-packages"
    py = await extend(
        h, base, squash(tmp_path / "py", ["opt/python/bin/python", f"{site}/pip/__init__.py"], b"py"), "python"
    )
    torch = await extend(
        h, py, squash(tmp_path / "torch", [f"{site}/torch/__init__.py", "usr/local/lib/libtorch.so"], b"torch"), "torch"
    )
    vllm = await extend(
        h, torch, squash(tmp_path / "vllm", [f"{site}/vllm/__init__.py", "usr/local/bin/vllm"], b"vllm"), "vllm"
    )
    report = await assess(h, picks(base, py, torch, vllm))
    assert report["report"]["verdict"] == "clean", report["report"]["findings"]
    assert report["report"]["findings"] == []
    assert report["acknowledgement_digest"] is None


async def test_exact_create_replays_skip_admission_and_changed_request_conflicts(composition, tmp_path, monkeypatch):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu")
    leaf = await extend(h, base, squash(tmp_path / "leaf", ["leaf"], b"leaf"), "leaf")
    selection = picks(base, leaf)
    report = await assess(h, selection)
    body = creation(selection, report)
    created = await publish_combination(h, body)
    assert created.status_code == 201, created.text
    async with h.factory() as session:
        attempts = await session.scalar(select(func.count()).select_from(MigrationInspection))

    def no_work(*args, **kwargs):
        pytest.fail("exact replay reached admission or assessment")

    monkeypatch.setattr(inspection_slots, "reserve", no_work)
    monkeypatch.setattr(service, "_assess", no_work)
    for _ in range(8):
        replay = await publish_combination(h, body)
        assert replay.status_code == 201 and replay.json() == created.json()
    async with h.factory() as session:
        assert await session.scalar(select(func.count()).select_from(MigrationInspection)) == attempts
    changed = await publish_combination(h, {**body, "name": "renamed"})
    assert changed.status_code == 409
    assert changed.json()["detail"]["reason"] == "composition-request-id-conflicts"
    foreign = await publish_combination(h, body, {**HUMAN, "X-User": "other"})
    assert foreign.status_code == 409


async def test_conflict_requires_exact_ack_for_create_start_and_each_resume(composition, tmp_path):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu")
    a = await extend(h, base, squash(tmp_path / "one", ["var/lib/dpkg/status", "value"], b"one"), "first")
    b = await extend(h, base, squash(tmp_path / "two", ["var/lib/dpkg/available", "value"], b"two"), "second")
    selection = picks(base, a, b)
    report = await assess(h, selection)
    reversed_report = await assess(h, picks(base, b, a))
    assert report["report"]["verdict"] == "acknowledgement-required"
    assert report["report"]["package_state_conflict_count"] == 1
    assert {"path-conflict", "package_state_conflict"} <= {item["code"] for item in report["report"]["findings"]}
    assert report["report"]["package_state_policy"].startswith("The topmost layer")
    ack = report["acknowledgement_digest"]
    assert ack != reversed_report["acknowledgement_digest"]
    body = creation(selection, report)
    assert (await publish_combination(h, body)).json()["detail"]["reason"] == "composition-acknowledgement-required"
    assert (await publish_combination(h, {**body, "acknowledgement_digest": WRONG})).status_code == 409
    assert (await publish_combination(h, {**body, "acknowledge_compatibility_risk": True})).status_code == 422
    allowed = await publish_combination(h, {**body, "acknowledgement_digest": ack})
    assert allowed.status_code == 201, allowed.text
    publication = allowed.json()
    launch = {
        "request_id": str(uuid4()),
        "image_id": publication["id"],
        "name": "native",
        "profile": "fixture",
        "timeout": 5,
        "command": ["/bin/true"],
    }
    assert (await h.client.post(NATIVE, json=launch, headers=HUMAN)).status_code == 409
    wrong_type = {**launch, "acknowledge_compatibility_risk": True, "report_digest": report["report_digest"]}
    assert (await h.client.post(NATIVE, json=wrong_type, headers=HUMAN)).status_code == 422
    intent = {"composition_acknowledgement_digest": ack}
    assert (
        await h.client.post(NATIVE, json={**launch, **intent, "restart_policy": "unless-stopped"}, headers=HUMAN)
    ).status_code == 409
    accepted = await h.client.post(NATIVE, json={**launch, **intent}, headers=HUMAN)
    assert accepted.status_code == 202, accepted.text
    item = accepted.json()
    async with h.factory() as session:
        row = await session.get(PalimpsestNativeInstance, item["id"])
        row.server_id, row.status = str(uuid4()), "retained"
        row.journal_json = {
            "run": {
                "status": "retained",
                "run_id": row.run_id,
                "server_id": row.server_id,
                "source_digest": row.manifest_digest,
                "outcome": "success",
                "keep": True,
                "enrolled": True,
                "deadline": int(time()) + 600,
            }
        }
        await session.commit()
    url = f"{NATIVE}/{item['id']}/resume"
    fresh = {"request_id": str(uuid4())}
    assert (await h.client.post(url, json=fresh, headers=HUMAN)).status_code == 409
    assert (
        await h.client.post(url, json={**fresh, "composition_acknowledgement_digest": WRONG}, headers=HUMAN)
    ).status_code == 409
    resumed = await h.client.post(url, json={**fresh, **intent}, headers=HUMAN)
    assert resumed.status_code == 202, resumed.text
    assert resumed.json()["composition"]["report_digest"] == report["report_digest"]
    assert len(h.scheduled) == 2
    async with h.factory() as session:
        audits = (await session.scalars(select(CompositionAudit).order_by(CompositionAudit.created_at))).all()
        assert [(a.action, a.actor, a.acknowledgement_digest, a.operation_id) for a in audits] == [
            ("create", "caller", ack, body["request_id"]),
            ("start", "caller", ack, launch["request_id"]),
            ("resume", "caller", ack, fresh["request_id"]),
        ]


@pytest.mark.parametrize(
    "case,findings",
    [
        ("architecture", {"architecture-mismatch"}),
        ("release", {"os-release-mismatch"}),
        ("base", {"base-mismatch"}),
        ("identity", {"identity-restoration"}),
        ("order", {"order-inversion"}),
        ("incomplete-listing", {"filesystem-unverified"}),
        ("duplicate", {"duplicate-digest"}),
    ],
)
async def test_hard_refusals_never_return_acknowledgement(composition, tmp_path, case, findings):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu")
    alternate = base
    if case in ("architecture", "release", "base"):
        alternate = await publish(
            h,
            squash(tmp_path / "alt", ["alternate"], b"not chosen"),
            "alternate",
            release="24.04" if case == "release" else "22.04",
            platform="linux/arm64" if case == "architecture" else "linux/amd64",
        )
    a = await extend(h, alternate, squash(tmp_path / "a", ["etc/.wh.machine-id"], b"nothing"), "first")
    if case == "incomplete-listing":
        maker = _Image(tmp_path / "b")
        attrs = maker.xattrs([(1, b"overlay.redirect", b"/other")])
        child = maker.directory([], xattr=attrs)
        payload = maker.finish(maker.directory([(b"redirected", child)])[0]).read_bytes()
    else:
        payload = squash(tmp_path / "b", ["etc/machine-id" if case == "identity" else "binary"], b"two")
    b = await extend(h, a, payload, "second")
    selection = picks(base, b, a) if case == "order" else picks(base, a, a if case == "duplicate" else b)
    report = await assess(h, selection)
    assert report["report"]["verdict"] == "refused"
    assert findings <= {item["code"] for item in report["report"]["findings"] if item["severity"] == "refusal"}
    assert report["acknowledgement_digest"] is None
    assert (await publish_combination(h, creation(selection, report, acknowledgement_digest=WRONG))).status_code == 422


@pytest.mark.parametrize("failure", ["invalid-spec", "no-output"])
async def test_entries_worker_failure_is_controlled(composition, tmp_path, monkeypatch, failure):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu")
    leaf = await extend(h, base, squash(tmp_path / "leaf", ["binary"], b"bin"), "leaf")
    run = migration_inspection._run

    def fail_entries(scratch, spec, mode, deadline):
        if mode == "composition-entries":
            if failure == "no-output":
                return None
            spec = {**spec, "records": {next(iter(spec["records"])): {"audience": None}}}
        return run(scratch, spec, mode, deadline)

    monkeypatch.setattr(migration_inspection, "_run", fail_entries)
    result = await h.client.post(CHECK, json=picks(base, leaf), headers=HUMAN)
    if failure == "invalid-spec":
        assert result.status_code == 422 and result.json()["detail"]["reason"] == "composition-root-or-payload-invalid"
        return
    # Missing listing output (timeout, crash, malformed output) is no evidence: the
    # report is a hard refusal with no acknowledgement path, as before reader v4.
    assert result.status_code == 200
    body = result.json()
    assert body["report"]["verdict"] == "refused"
    assert body["acknowledgement_digest"] is None
    assert "filesystem-unverified" in {item["code"] for item in body["report"]["findings"]}


@pytest.mark.parametrize("case,reason", [("cycle", "cyclic-chain"), ("missing", "incomplete-chain")])
async def test_corrupt_origin_chain_refused_before_listing(composition, tmp_path, monkeypatch, case, reason):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu")
    leaf = await extend(h, base, squash(tmp_path / "leaf", ["binary"], b"bin"), "leaf")
    async with h.factory() as session:
        row = await session.get(ImageOrigin, leaf["id"])
        if case == "cycle":
            row.base_id, row.base_digest = leaf["id"], leaf["manifest_digest"]
        else:
            row.base_id, row.base_digest = None, None
        await session.commit()
    monkeypatch.setattr(service, "_assess", no_copy)
    result = await h.client.post(CHECK, json=picks(base, leaf), headers=HUMAN)
    assert result.status_code == 422 and result.json()["detail"]["reason"] == reason


async def test_ack_cannot_override_acl_quota_destination_or_integrity(composition, tmp_path, monkeypatch):
    h = composition
    base = await publish(h, squash(tmp_path / "base", ["base"], b"ubuntu"), "ubuntu", visibility="internal")
    a = await extend(h, base, squash(tmp_path / "a", ["dpkg", "value"], b"one"), "first", visibility="private")
    b = await extend(h, base, squash(tmp_path / "b", ["dpkg", "value"], b"two"), "second", visibility="internal")
    selection = picks(base, a, b)
    report = await assess(h, selection)
    body = creation(selection, report, ack=True)
    assert report["report"]["audience"] == {"visibility": "private", "owner": "caller", "project": "alpha"}
    assert (await publish_combination(h, body, {**HUMAN, "X-User": "other"})).status_code == 404
    assert (await publish_combination(h, body, {**HUMAN, "X-Key": "publish-only"})).status_code == 403
    assert (
        await publish_combination(h, body, {**HUMAN, "X-Remove-Action": "images:composition_create"})
    ).status_code == 403
    assert (await publish_combination(h, {**body, "visibility": "public"})).status_code == 422
    assert (await publish_combination(h, {**body, "report_digest": WRONG})).status_code == 409
    async with h.factory() as session:
        await image_quota.assign_tier(session, "user", "caller", "free", "test-admin")
        await session.commit()
    first = await publish_combination(h, {**body, "request_id": str(uuid4()), "name": "private-name-two"})
    assert first.status_code == 201, first.text
    assert first.json()["visibility"] == "private"
    detail = f"/v1/published-images/{first.json()['id']}"
    assert (await h.client.get(detail, headers={**HUMAN, "X-User": "other"})).status_code == 404
    quota = await publish_combination(h, body)
    assert quota.status_code == 403 and quota.json()["detail"]["code"] == "image_count_limit"
    async with h.factory() as session:
        await image_quota.assign_tier(session, "user", "caller", "paid", "test-admin")
        await session.commit()

    def missing(*args, **kwargs):
        raise HTTPException(409, "fake destination has no bytes")

    with monkeypatch.context() as patch:
        patch.setattr(migration_payloads, "pin_launch_payloads", missing)
        patch.setattr(publications, "_publish_no_replace", no_copy)
        refused = await publish_combination(h, body)
        assert (
            refused.status_code == 409
            and refused.json()["detail"]["reason"] == "composition-destination-payload-unavailable"
        )
    forged = publication_manifest(b"hsqs")
    forged["source"]["metadata"] = {"composition": {"verdict": "clean"}}
    assert (await publish_manifest(h, forged, name="forged")).status_code == 422
    h.store.blob_path(a["nodes"][-1]["digest"]).write_bytes(b"corrupt")
    assert (await publish_combination(h, body)).status_code == 409
    async with h.factory() as session:
        assert await session.scalar(select(func.count()).select_from(CompositionRecord)) == 1
