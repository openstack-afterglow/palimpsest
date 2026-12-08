"""Native profile authority with a synthetic Keystone and an isolated SQL read boundary."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from test_auth import ORIGINAL_SUBJECT, PROJECT_A, keystone_http, settings  # noqa: F401

from palimpsest_hub.api import hub, instances, native_instances, packages, published_images
from palimpsest_hub.auth import validate_token
from palimpsest_hub.config import NativeSQLProfile, default_project_namespace, get_settings
from palimpsest_hub.services import base_migrations, layer_compositions
from palimpsest_hub.services import instances as ordinary_instances
from palimpsest_hub.services import native_principal as principal
from palimpsest_hub.services import native_state_runtime as runtime
from palimpsest_hub.services import published_images as publication_service
from palimpsest_hub.services.native_state_evidence import digest

_USER = "b" * 32
_MANIFEST = "sha256:" + "a" * 64
_PATH = "/v1/native-instances"
_HEADERS = {"X-Auth-Token": ORIGINAL_SUBJECT}


@pytest.fixture
async def native_authority(keystone_http, monkeypatch):  # noqa: F811 — pytest resolves the imported fixture by name
    keystone_http["user_id"] = _USER
    keystone_http["token_roles"] = keystone_http["project_roles"] = ["manager"]
    config = get_settings()
    config.palimpsest_hub_native_sql_enabled = True
    config.palimpsest_hub_package_forbidden_project_ids = [PROJECT_A]
    profile = NativeSQLProfile(
        enabled=True,
        environment_id=str(uuid4()),
        preparation_generation="prep",
        credentials_generation="creds",
        project_id=PROJECT_A,
        user_id=_USER,
        manifest_digest=_MANIFEST,
        share_id=str(uuid4()),
        export="10.0.0.1:6789:/fixture",
        publication_root="/fixture",
        ceph_fs_name="cephfs",
        ceph_data_pool="data",
        ceph_issuer_client="client.fixture",
    )
    config.palimpsest_hub_native_profiles = {"approved": profile}
    binding = SimpleNamespace(
        environment_id=profile.environment_id,
        profile_alias="approved",
        profile_digest=digest(profile.model_dump(mode="json")),
        manifest_digest=profile.manifest_digest,
    )

    async def read_bindings(settings, project, user):  # noqa: F811 — local stub parameter, not the fixture
        assert settings is config
        return [binding] if (project, user) == (PROJECT_A, profile.user_id) else []

    lookup = AsyncMock(side_effect=read_bindings)
    monkeypatch.setattr(principal, "_read_bindings", lookup)

    async def authorized(settings, actor, *args, **kwargs):  # noqa: F811 — local stub parameter, not the fixture
        assert settings is config
        assert (actor["project_id"], actor["user_id"], actor["token"]) == (PROJECT_A, _USER, ORIGINAL_SUBJECT)
        assert actor["native_profile"] is True
        assert actor["native_identity"] == (PROJECT_A, _USER)
        assert actor["package_actions"] <= principal.NATIVE_ACTIONS
        return {"admitted": True}

    mutate = AsyncMock(side_effect=authorized)
    list_instances = AsyncMock(side_effect=authorized)
    get = AsyncMock(side_effect=authorized)
    monkeypatch.setattr(native_instances, "mutate", mutate)
    monkeypatch.setattr(native_instances.service, "list_instances", list_instances)
    monkeypatch.setattr(native_instances.service, "get", get)

    app = FastAPI()
    for router in (hub.router, instances.router, native_instances.router, packages.router, published_images.router):
        app.include_router(router, prefix="/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://fixture.invalid") as client:
        yield SimpleNamespace(
            client=client,
            keystone=keystone_http,
            settings=config,
            profile=profile,
            binding=binding,
            lookup=lookup,
            mutate=mutate,
            list_instances=list_instances,
            get=get,
        )


def _launch():
    return {
        "request_id": str(uuid4()),
        "name": "canary",
        "image_id": str(uuid4()),
        "profile": "approved",
        "timeout": 10,
        "command": ["true"],
        "phase": "cpu",
        "keep": True,
    }


def _native_requests():
    instance = f"{_PATH}/{uuid4()}"
    return (
        ("POST", _PATH, {"json": _launch()}, 202),
        ("POST", f"{instance}/resume", {"json": {"request_id": str(uuid4())}}, 202),
        ("GET", _PATH, {}, 200),
        ("GET", instance, {}, 200),
        ("DELETE", instance, {}, 202),
    )


async def test_protected_profile_has_only_native_route_authority(native_authority):
    fixture = native_authority
    for method, path, kwargs, status in _native_requests():
        response = await fixture.client.request(method, path, headers=_HEADERS, **kwargs)
        assert response.status_code == status, response.text
        assert response.json() == {"admitted": True}
    assert [call.args[2] for call in fixture.mutate.await_args_list] == ["create", "resume", "delete"]
    for method, path in (
        ("GET", "/v1/images"),
        ("GET", "/v1/published-images"),
        ("POST", "/v1/published-images"),
        ("GET", f"/v1/projects/{default_project_namespace(PROJECT_A)}/keys"),
        ("GET", "/v1/instances"),
    ):
        response = await fixture.client.request(method, path, headers=_HEADERS)
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["code"] == "ADMIN_CREDENTIAL_FORBIDDEN"
    assert fixture.lookup.await_count == 5
    with pytest.raises(HTTPException) as exc:
        await ordinary_instances._fresh_subject(fixture.mutate.await_args.args[1], None)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "ADMIN_CREDENTIAL_FORBIDDEN"


@pytest.mark.parametrize(
    "fault",
    [
        "absent",
        "ambiguous",
        "unbound",
        "stale-alias",
        "stale-profile",
        "wrong-manifest",
        "wrong-environment",
        "disabled-profile",
        "different-user",
        "protected-user",
    ],
)
async def test_protected_profile_binding_is_exact_and_manifest_bound(native_authority, fault):
    fixture = native_authority
    if fault == "absent":
        fixture.lookup.side_effect = None
        fixture.lookup.return_value = []
    elif fault == "ambiguous":
        fixture.lookup.side_effect = None
        fixture.lookup.return_value = [fixture.binding, SimpleNamespace(manifest_digest=None)]
    elif fault == "unbound":
        fixture.binding.manifest_digest = None
    elif fault == "stale-alias":
        fixture.binding.profile_alias = "old"
    elif fault == "stale-profile":
        fixture.binding.profile_digest = "sha256:" + "e" * 64
    elif fault == "wrong-manifest":
        fixture.binding.manifest_digest = "sha256:" + "e" * 64
    elif fault == "wrong-environment":
        fixture.binding.environment_id = str(uuid4())
    elif fault == "disabled-profile":
        fixture.settings.palimpsest_hub_native_profiles["approved"] = fixture.profile.model_copy(
            update={"enabled": False}
        )
    elif fault == "different-user":
        fixture.keystone["user_id"] = "f" * 32
    else:
        fixture.settings.palimpsest_hub_package_forbidden_user_ids = [_USER]
    for method, path, kwargs, _ in _native_requests():
        response = await fixture.client.request(method, path, headers=_HEADERS, **kwargs)
        assert response.status_code == 403, response.text
        assert response.json()["detail"]["code"] == "ADMIN_CREDENTIAL_FORBIDDEN"
    for service in (fixture.mutate, fixture.list_instances, fixture.get):
        service.assert_not_awaited()


@pytest.mark.parametrize(
    ("change", "status"),
    [
        ({"token_roles": ["service"]}, 403),
        ({"project_roles": ["member", "service"]}, 403),
        ({"token_methods": ["application_credential"]}, 403),
        ({"delegated": True}, 403),
        ({"subject_scope": "system", "system_roles": ["admin"]}, 401),
        ({"subject_scope": "domain", "token_markers": {"domain": {"id": "default", "name": "Default"}}}, 401),
        ({"system_roles": ["admin"]}, 403),
        ({"system_roles": ["manager"]}, 403),
        ({"system_roles": ["service"]}, 403),
        ({"project_roles": []}, 403),
        ({"user_enabled": False}, 403),
        ({"project_enabled": False}, 403),
        ({"domains": {"default": {"id": "default", "enabled": False}}}, 403),
    ],
)
async def test_native_profile_retains_token_and_current_owner_vetoes(native_authority, change, status):
    fixture = native_authority
    fixture.keystone.update(change)
    response = await fixture.client.get(_PATH, headers=_HEADERS)
    assert response.status_code == status, response.text
    fixture.list_instances.assert_not_awaited()


async def test_native_reader_can_read_but_cannot_use_stale_token_write_or_control(native_authority):
    fixture = native_authority
    fixture.keystone["project_roles"] = ["reader"]
    for method, path, kwargs, status in _native_requests():
        response = await fixture.client.request(method, path, headers=_HEADERS, **kwargs)
        assert response.status_code == (status if method == "GET" else 403), response.text
    fixture.mutate.assert_not_awaited()


async def test_native_route_never_uses_admin_target_path(native_authority):
    fixture = native_authority
    fixture.keystone.update(subject_scope="system", system_roles=["admin"])
    response = await fixture.client.get(_PATH, headers=_HEADERS | {"X-Target-Project-Id": PROJECT_A})
    assert response.status_code == 403
    fixture.lookup.assert_not_awaited()
    fixture.list_instances.assert_not_awaited()


async def test_non_protected_principal_and_disabled_routes_do_not_query_binding(native_authority):
    fixture = native_authority
    token = validate_token(ORIGINAL_SUBJECT, PROJECT_A)
    fixture.settings.palimpsest_hub_package_forbidden_project_ids = ["e" * 32]
    actor = await principal.get_native_principal(fixture.settings, token)
    assert actor["native_profile"] is True and actor["native_identity"] is None
    assert actor["package_actions"] == principal.NATIVE_ACTIONS
    fixture.settings.palimpsest_hub_package_forbidden_project_ids = [PROJECT_A]
    fixture.settings.palimpsest_hub_native_sql_enabled = False
    for method, path, kwargs, _ in _native_requests():
        response = await fixture.client.request(method, path, headers=_HEADERS, **kwargs)
        assert response.status_code == 503
        assert response.json() == {"detail": "Native SQL authority unavailable"}
    fixture.lookup.assert_not_awaited()


async def test_reader_identity_veto_is_not_exempted_by_binding(native_authority):
    fixture = native_authority
    reader = "c" * 32
    fixture.keystone["user_id"] = reader
    profile = fixture.profile.model_copy(update={"user_id": reader})
    fixture.settings.palimpsest_hub_native_profiles["approved"] = profile
    fixture.binding.profile_digest = digest(profile.model_dump(mode="json"))
    fixture.lookup.side_effect = None
    fixture.lookup.return_value = [fixture.binding]
    response = await fixture.client.get(_PATH, headers=_HEADERS)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["message"] == "The validator identity cannot own package keys"
    fixture.list_instances.assert_not_awaited()


@pytest.mark.parametrize("action", ["create", "resume", "delete"])
async def test_background_and_effects_recheck_exact_native_actor(native_authority, monkeypatch, action):
    fixture = native_authority
    plan = {
        "action": action,
        "settings": fixture.settings,
        "project": PROJECT_A,
        "actor": _USER,
        "native_identity": (PROJECT_A, _USER),
        "profile_data": fixture.profile.model_dump(mode="json"),
        "installation": "fixture",
        "authority_epoch": 1,
        "instance": str(uuid4()),
        "image": str(uuid4()),
    }
    original = {"token": ORIGINAL_SUBJECT, "project_id": PROJECT_A, "user_id": _USER}
    publication = {"id": plan["image"], "manifest_digest": _MANIFEST}
    prepared = {"plan": plan, "original": original, "published": publication, "factory": None}

    @asynccontextmanager
    async def connect():
        yield object()

    async def provider(token_info):
        assert token_info["native_identity"] == (PROJECT_A, _USER)
        assert token_info["token"] == ORIGINAL_SUBJECT
        yield SimpleNamespace(
            _afterglow_project_id=PROJECT_A,
            _afterglow_user_id=_USER,
            _afterglow_token=ORIGINAL_SUBJECT,
            session=SimpleNamespace(request=lambda *args, **kwargs: None),
        )

    async def resolve(_factory, image, actor):
        assert image == plan["image"]
        assert actor["native_identity"] == (PROJECT_A, _USER)
        assert actor["package_actions"] == principal.NATIVE_ACTIONS
        return publication

    def execute(engine, fence, prepared, actor, conn, loop):
        effect_actor = asyncio.run_coroutine_threadsafe(runtime._authorize(actor, conn, plan, prepared), loop).result()
        assert effect_actor["native_identity"] == (PROJECT_A, _USER)
        fixture.binding.manifest_digest = None
        with pytest.raises(HTTPException) as exc:
            asyncio.run_coroutine_threadsafe(runtime._authorize(actor, conn, plan, prepared), loop).result()
        assert exc.value.status_code == 403
        return "fixture-outcome"

    transition = AsyncMock()
    settle = AsyncMock()
    monkeypatch.setattr(runtime, "require_sql_authority", AsyncMock(return_value=("fixture", 1)))
    monkeypatch.setattr(
        runtime.reads,
        "_owned",
        AsyncMock(
            return_value=SimpleNamespace(
                sql_journal_json='{"allocation_deadline":10}',
            )
        ),
    )
    monkeypatch.setattr(runtime, "get_os_conn", provider)
    monkeypatch.setattr(runtime, "transition", transition)
    monkeypatch.setattr(runtime, "settle_operation", settle)
    monkeypatch.setattr(runtime, "_execute", execute)
    monkeypatch.setattr(publication_service, "resolve_image", resolve)
    engine, fence = SimpleNamespace(connect=connect), object()
    await runtime._run(engine, fence, prepared)
    transition.assert_awaited_once_with(engine, fence, "claim")
    settle.assert_awaited_once_with(engine, fence, "fixture-outcome")
    assert fixture.lookup.await_count == 4


@pytest.mark.parametrize(
    ("module", "action", "status"),
    [
        (base_migrations, "images:migration_read", 403),
        (layer_compositions, "images:composition_read", 404),
    ],
)
async def test_native_writer_still_needs_manifest_gate_reads(
    native_authority, tmp_path, monkeypatch, module, action, status
):
    fixture = native_authority
    policy = tmp_path / "policy.yaml"
    policy.write_text(f'"{action}": "!"\n')
    fixture.settings.oslo_policy_policy_file = str(policy)
    actor = await principal.get_native_principal(fixture.settings, validate_token(ORIGINAL_SUBJECT, PROJECT_A))
    assert "packages:write" in actor["package_actions"] and action not in actor["package_actions"]

    published = {"id": str(uuid4()), "manifest_digest": _MANIFEST, "storage_binding": {}, "manifest": {}}
    row = SimpleNamespace(
        visibility="internal", project_id=PROJECT_A, manifest_digest=_MANIFEST, storage_binding_json={}
    )

    @asynccontextmanager
    async def factory():
        yield SimpleNamespace(get=AsyncMock(return_value=row))

    monkeypatch.setattr(module, "_binding", AsyncMock(return_value=object()))
    with pytest.raises(HTTPException) as exc:
        await module.prepare_launch(factory, None, actor, published)
    assert exc.value.status_code == status


@pytest.mark.parametrize("manifest", [_MANIFEST, "sha256:" + "e" * 64, None])
async def test_native_plan_requires_current_sql_profile_binding(native_authority, monkeypatch, manifest):
    fixture = native_authority
    actor = await principal.get_native_principal(fixture.settings, validate_token(ORIGINAL_SUBJECT, PROJECT_A))
    monkeypatch.setattr(runtime, "require_sql_authority", AsyncMock(return_value=("fixture", 1)))
    monkeypatch.setattr(runtime, "_replay", AsyncMock(return_value=(None, None)))

    async def execute(query, params):
        assert query is runtime._SNAPSHOT
        assert (params["profile"], params["profile_digest"]) == ("approved", fixture.binding.profile_digest)
        assert params["environment"] == fixture.binding.environment_id
        snapshot = SimpleNamespace(
            manifest_digest=manifest,
            journal_epoch=1,
            grant_digest=_MANIFEST,
            preparation_digest=_MANIFEST,
            evidence_json="{}",
            approval_json="{}",
            usage_json="{}",
        )
        return SimpleNamespace(one_or_none=lambda: snapshot)

    connection = SimpleNamespace(execute=execute)
    if manifest != _MANIFEST:
        with pytest.raises(HTTPException) as exc:
            await runtime._plan(connection, fixture.settings, actor, "create", None, _launch())
        assert exc.value.status_code == 409
    else:
        result, plan = await runtime._plan(connection, fixture.settings, actor, "create", None, _launch())
        assert result is None and plan["native_identity"] == (PROJECT_A, _USER)
