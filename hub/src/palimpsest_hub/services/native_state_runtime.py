"""Native API admission and single live execution from the canonical SQL ledger."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import shlex
import tempfile
import time
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    PublicFormat,
    load_pem_private_key,
    load_ssh_private_key,
)
from fastapi import HTTPException
from palimpsest_local.cloud_env import CloudEnv, CloudEnvError
from palimpsest_local.image_manifest import native_image_projection
from palimpsest_local.native_material import private_bytes
from palimpsest_local.nova_native_cloud import NativeCloud, _native_plan, native_delivery_preflight
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from palimpsest_hub.auth import get_os_conn, validate_token
from palimpsest_hub.config import NativeSQLProfile
from palimpsest_hub.migration_models import CompositionAudit, MigrationAudit
from palimpsest_hub.services import native_state_reads as reads
from palimpsest_hub.services import preflight
from palimpsest_hub.services.hub_store import HubStoreError
from palimpsest_hub.services.instances import request_project, require_instance_control
from palimpsest_hub.services.native_instances import (
    _admit_launch,
    _approval_source,
    _digest,
    _native_preflight_need,
    _NativeNamespace,
    _result_projection,
    _scope,
    _select_published,
    _verify_published_storage,
)
from palimpsest_hub.services.native_principal import get_native_principal, require_native_write
from palimpsest_hub.services.native_state_admission import admit
from palimpsest_hub.services.native_state_cleanup import claim_cleanup, cleanup_permit
from palimpsest_hub.services.native_state_connection import (
    NATIVE_API,
    NATIVE_SECRETS,
    NativeStateError,
    UnknownNativeCommit,
    native_engine,
    require_sql_authority,
)
from palimpsest_hub.services.native_state_effects import ExecutorFence, TerminalOutcome, settle_operation, transition
from palimpsest_hub.services.native_state_evidence import (
    EffectReceipt,
    JournalBinding,
    JournalCipher,
    MountBinding,
    NativeEvidenceError,
    ReceiptSpool,
    digest,
)
from palimpsest_hub.services.native_state_journal import save_run
from palimpsest_hub.services.native_state_keys import journal_cipher
from palimpsest_hub.services.native_state_recovery import legacy_absence
from palimpsest_hub.services.worker_leases import run_blocking

_EVIDENCE_ROOT = Path("/var/lib/palimpsest/native-evidence")
_SCRATCH = Path("/dev/shm")
_RUNTIME_FAILURES = (
    CloudEnvError,
    NativeEvidenceError,
    NativeStateError,
    SQLAlchemyError,
    OSError,
    ValueError,
    KeyError,
)
_RUN_FIELDS = (
    "schema",
    "run_id",
    "phase",
    "status",
    "exit_code",
    "grant_id",
    "source_digest",
    "source_project_id",
    "package_sha256",
    "deadline",
    "seed_deadline",
    "allocation_seconds",
    "allocation_deadline",
    "cleanup_reserve_seconds",
    "flavor_id",
    "flavor_name",
    "boot_gib",
    "keep",
    "outcome",
    "server_id",
    "nova_post_unix",
    "budget_exceeded",
    "enrollment_intent",
    "enrolled",
    "client_cert_sha256",
    "client_cert_expires_unix",
    "carrier_build_intent",
    "carrier_build_unit",
    "carrier_build_terminal",
    "carrier_removed",
    "server_absent_unix",
    "nova_post_to_absence_seconds",
    "last_resume",
)
_RESOURCE_FIELDS = {
    "native_ports": ("description", "fixed_ips", "security_group_ids"),
    "native_volumes": ("boot_gib", "image_id"),
    "native_servers": ("boot_volumes",),
    "native_images": ("sha256",),
    "native_ssh_keys": ("line", "worker_id", "deadline"),
    "access_rules": (
        "provider",
        "type",
        "run_role",
        "marker",
        "access_to",
        "level",
        "binding",
        "binding_digest",
        "caps",
        "command_pending",
        "no_call",
        "key_digest",
    ),
}
_RESOURCE_STATES = {"creating": "planned", "deleting": "retiring", "confirmed": "confirmed"}
_SNAPSHOT = text("""
SELECT m.journal_epoch, e.marker, e.worker_id, p.preparation_digest, p.evidence_json, g.digest AS grant_digest,
       g.approval_json, u.usage_json, b.manifest_digest
FROM palimpsest_native_state_schema m JOIN palimpsest_native_environments e ON m.singleton=1
JOIN palimpsest_native_bindings b ON b.environment_id=e.environment_id
  AND BINARY b.profile_alias=BINARY :profile AND BINARY b.profile_digest=BINARY :profile_digest
JOIN palimpsest_native_preparations p ON p.environment_id=e.environment_id AND p.generation=e.preparation_generation
JOIN palimpsest_native_grants g ON g.environment_id=e.environment_id AND g.grant_id=COALESCE(:grant_id,e.grant_id)
JOIN palimpsest_native_grant_usage u ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id
WHERE e.environment_id=:environment AND e.project_id=:project AND e.user_id=:actor AND e.share_id=:share
  AND BINARY e.export_path=BINARY :export AND e.preparation_generation=:generation
  AND p.credential_generation=:credential_generation
""")
_CLEANUP_AUTHORITY = text("""
SELECT g.grant_id, g.grant_id=:grant_id AS original
FROM palimpsest_native_grants g JOIN palimpsest_native_grant_usage u
  ON u.environment_id=g.environment_id AND u.grant_id=g.grant_id
WHERE g.environment_id=:environment
  AND g.cleanup_expires_us>CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED)
  AND ((g.grant_id=:grant_id AND u.state<>'historical') OR
       (u.state='eligible'
        AND JSON_EQUALS(JSON_EXTRACT(g.approval_json,'$.actions'),JSON_ARRAY('cleanup'))
        AND JSON_VALUE(g.approval_json,'$.cleanup_of_grant_id')=:grant_id))
ORDER BY original DESC, g.grant_id LIMIT 2
""")
_PUBLICATION = text("""
SELECT SHA2(manifest_json,256) AS publication_sha, SHA2(storage_binding_json,256) AS storage_sha,
       SHA2(m.seal,256) AS migration_sha, SHA2(c.seal,256) AS composition_sha,
       i.manifest_json, i.storage_binding_json, i.visibility, i.project_id, i.created_by
FROM palimpsest_hub_published_images i
LEFT JOIN palimpsest_hub_migration_records m ON m.image_id=i.id
LEFT JOIN palimpsest_hub_composition_records c ON c.image_id=i.id
WHERE i.id=:image AND i.manifest_digest=:manifest
""")


def _json(value, *, optional=False):
    if value is None and optional:
        return None
    result = json.loads(value)
    if not isinstance(result, dict):
        raise NativeStateError("invalid native SQL evidence shape")
    return result


async def _cipher(settings, plan) -> JournalCipher:
    row = plan["snapshot"]
    bindings = (
        ()
        if row is None
        else tuple(
            (_binding(plan, purpose), envelope)
            for purpose, envelope in (("command", row.protected_command), ("correlation_nonce", row.protected_nonce))
            if envelope is not None
        )
    )
    async with plan["engine"].connect() as connection:
        return await journal_cipher(
            connection,
            active_key_id=settings.palimpsest_hub_native_journal_active_key_id,
            installation=plan["installation"],
            epoch=plan["epoch"],
            instance_id=None if row is None else row.id,
            bindings=bindings,
            secrets_root=NATIVE_SECRETS,
        )


def _binding(plan, purpose):
    return JournalBinding(
        plan["installation"], plan["environment"], plan["project"], plan["run"], purpose, 1, plan["epoch"]
    )


async def _replay(connection, actor, action, identity, request):
    if action == "create":
        project = reads._scope(actor)["project"]
        row = (
            await connection.execute(
                text(reads._PROJECT_ROWS + " AND request_id=:request"),
                {"project": project, "request": request["request_id"]},
            )
        ).one_or_none()
        if row is not None:
            if row.historical or row.created_by != actor["user_id"] or row.request_digest != _digest(request):
                raise reads._conflict()
            return await reads.project_for_actor(row, actor), None
        if await reads._resume_request(connection, project, request["request_id"]) is not None:
            raise reads._conflict()
        return None, None
    row = await reads._owned(connection, actor, identity, runtime=True)
    if row.historical:
        raise reads._conflict()
    if action == "delete":
        if row.status == "deleted":
            return await reads.project_for_actor(row, actor), row
        if row.status not in {"retained", "error", "held"}:
            raise reads._conflict()
    else:
        project = reads._scope(actor)["project"]
        prior = await reads._resume_request(connection, project, request["request_id"])
        if prior is not None:
            if prior.instance_id != identity or prior.request_digest != _digest(request):
                raise reads._conflict()
            return (await reads.project_for_actor(row, actor)) | {"resume_request_id": request["request_id"]}, row
        if row.status != "retained" or await connection.scalar(
            text(reads._PROJECT_ROWS + " AND request_id=:request"),
            {"project": project, "request": request["request_id"]},
        ):
            raise reads._conflict()
    return None, row


async def _plan(connection, settings, actor, action, identity, request):
    installation, authority_epoch = await require_sql_authority(connection, settings, secrets_root=NATIVE_SECRETS)
    scope = reads._scope(actor)
    replay, row = await _replay(connection, actor, action, identity, request)
    if replay is not None:
        return replay, None
    name = request["profile"] if row is None else row.profile
    profile = settings.palimpsest_hub_native_profiles.get(name)
    if not isinstance(profile, NativeSQLProfile) or not profile.enabled:
        raise reads.unavailable()
    if (profile.project_id, profile.user_id) != (scope["project"], scope["actor"]):
        raise HTTPException(403, "Native execution requires the exact original caller profile identity")
    profile_data = profile.model_dump(mode="json")
    profile_sha = digest(profile_data)
    if row is not None and (row.profile_digest, row.environment_id, row.preparation_generation) != (
        profile_sha,
        profile.environment_id,
        profile.preparation_generation,
    ):
        raise reads._conflict()
    plan = dict(
        action=action,
        installation=installation,
        authority_epoch=authority_epoch,
        instance=identity or str(uuid4()),
        operation=str(uuid4()),
        owner=str(uuid4()),
        request=None if request is None else request["request_id"],
        fingerprint=_digest(request or {"action": action, "id": identity}),
        actor=actor["user_id"],
        project=actor["project_id"],
        native_identity=actor.get("native_identity"),
        controller=settings.palimpsest_hub_native_controller_id,
        environment=profile.environment_id,
        generation=profile.preparation_generation,
        credential_generation=profile.credentials_generation,
        profile=name,
        profile_digest=profile_sha,
        image=request["image_id"] if row is None else row.image_id,
        grant_id=None if row is None else row.grant_id,
        share=profile.share_id,
        export=profile.export,
        run="native-" + uuid4().hex if row is None else row.run_id,
        display=request["name"] if row is None else row.display_name,
        keep=request["keep"] if row is None else bool(row.retain_requested),
        snapshot=row,
        profile_data=profile_data,
        request_data=request,
        settings=settings,
    )
    if action == "delete" and row.status == "held":
        permit = await cleanup_permit(connection, plan["environment"], row.id)
        if permit is None:
            raise reads._conflict()
        plan["cleanup_permit"] = permit
        plan["grant_id"] = permit["grant_id"]
    elif action == "delete":
        choices = (await connection.execute(_CLEANUP_AUTHORITY, plan)).all()
        if not choices or (not choices[0].original and len(choices) != 1):
            raise reads._conflict()
        plan["grant_id"] = choices[0].grant_id
    snapshot = (await connection.execute(_SNAPSHOT, plan)).one_or_none()
    if snapshot is None or snapshot.manifest_digest != profile.manifest_digest:
        raise reads._conflict()
    if profile.project_id in settings.palimpsest_hub_package_forbidden_project_ids and (
        snapshot.manifest_digest is None or plan["native_identity"] != (profile.project_id, profile.user_id)
    ):
        raise HTTPException(403, "Native execution requires the exact manifest-bound profile identity")
    if snapshot.journal_epoch != authority_epoch:
        raise NativeStateError("native SQL authority changed during planning")
    if "cleanup_permit" in plan and snapshot.grant_digest != plan["cleanup_permit"]["grant_digest"]:
        raise reads._conflict()
    journal = {} if row is None else _json(row.sql_journal_json)
    epoch = authority_epoch if row is None else journal["journal_epoch"]
    if type(epoch) is not int or not 1 <= epoch <= authority_epoch:
        raise NativeStateError("native journal epoch is outside the active SQL authority")
    plan.update(
        epoch=epoch,
        grant_digest=snapshot.grant_digest,
        preparation_digest=snapshot.preparation_digest,
        preparation=_json(snapshot.evidence_json),
        native_snapshot=snapshot,
        approval=_json(snapshot.approval_json),
        usage=_json(snapshot.usage_json),
        journal=journal,
        journal_digest=None if row is None else hashlib.sha256(row.sql_journal_json.encode()).hexdigest(),
        manifest=None if row is None else row.manifest_digest,
        phase=request["phase"] if row is None else journal["phase"],
        timeout=request["timeout"] if row is None else journal["timeout"],
    )
    if action == "create" and "recovery" in plan["approval"]:
        prior = plan["approval"]["recovery"]["runs"]
        rows = (
            (
                await connection.execute(
                    text(
                        "SELECT r.run_id,r.kind,r.provider_id,r.evidence_json FROM palimpsest_native_resources r "
                        "WHERE r.environment_id=:environment AND r.state='absent' "
                        "AND JSON_CONTAINS_PATH(:runs,'one',CONCAT('$.\"',r.run_id,'\"')) "
                        "ORDER BY r.run_id,r.kind,r.incarnation LIMIT 4097"
                    ),
                    plan | {"runs": json.dumps(prior, separators=(",", ":"))},
                )
            )
            .mappings()
            .all()
        )
        if len(rows) > 4096:
            raise NativeStateError("native recovery resource evidence exceeds the review bound")
        plan["recovery_absence"] = [
            {
                "run_id": value["run_id"],
                "kind": value["kind"],
                "provider_id": value["provider_id"],
                "evidence": _json(value["evidence_json"]),
            }
            for value in rows
        ] + [value for value in await legacy_absence(connection, plan["environment"]) if value["run_id"] in prior]
    if action == "create" and plan["phase"] == "gpu":
        plan["cpu_gate"] = (
            await connection.scalar(
                text(
                    "SELECT EXISTS(SELECT 1 FROM palimpsest_native_instances i "
                    "WHERE i.environment_id=:environment AND i.preparation_generation=:generation AND NOT i.historical "
                    "AND i.status='deleted' AND JSON_VALUE(i.sql_journal_json,'$.run.phase')='cpu' "
                    "AND JSON_VALUE(i.sql_journal_json,'$.run.outcome')='success' "
                    "AND JSON_VALUE(i.sql_journal_json,'$.run.source_digest')=:source "
                    "AND JSON_VALUE(i.sql_journal_json,'$.run.package_sha256')=:package "
                    "AND JSON_EXTRACT(i.sql_journal_json,'$.verified_result.success')='true')"
                ),
                plan
                | {"source": plan["approval"]["source_digest"], "package": plan["approval"]["source_package_sha256"]},
            )
        ) == 1
    if row is not None:
        resources = (
            await connection.execute(
                text(
                    "SELECT kind,evidence_json FROM palimpsest_native_resources WHERE "
                    "environment_id=:environment AND run_id=:run AND state<>'absent' ORDER BY kind,incarnation"
                ),
                plan,
            )
        ).all()
        plan["resources"] = {record.kind: {plan["run"]: _json(record.evidence_json)} for record in resources}
        if len(resources) != len(plan["resources"]):
            raise NativeStateError("multiple active native resource incarnations")
    return None, plan


async def _fresh_actor(original, plan):
    fresh = await run_blocking(validate_token, original["token"], plan["project"])
    if (fresh["project_id"], fresh["user_id"]) != (plan["project"], plan["actor"]):
        raise HTTPException(403, "Native original caller authorization changed")
    current = await get_native_principal(plan["settings"], fresh)
    if current["native_identity"] != plan["native_identity"]:
        raise HTTPException(403, "Native profile authorization changed")
    return current


@asynccontextmanager
async def _caller(original, plan):
    actor = await _fresh_actor(original, plan)
    async with asynccontextmanager(get_os_conn)(token_info=actor) as conn:
        _scope(actor, conn, plan["profile_data"])
        # This connection is not shared with ordinary routes. A mutation must not be replayed by the transport.
        original_request = conn.session.request

        def request(url, method, **kwargs):
            if method.upper() not in {"GET", "HEAD", "OPTIONS"}:
                kwargs.update(connect_retries=0, status_code_retries=0, allow_reauth=False, redirect=False)
            return original_request(url, method, **kwargs)

        conn.session.request = request
        yield actor, conn


async def _authorize(actor, conn, plan, prepared=None):
    current = await _fresh_actor(actor, plan)
    request_project(current, conn)
    _scope(current, conn, plan["profile_data"])
    if plan["action"] == "delete":
        require_instance_control(current, SimpleNamespace(project_id=plan["project"], created_by=plan["actor"]))
        return current
    require_native_write(current)
    if prepared is not None:
        from palimpsest_hub.services.published_images import resolve_image

        if await resolve_image(prepared["factory"], plan["image"], current) != prepared["published"]:
            raise CloudEnvError("native publication or audience changed; HOLD")
    return current


async def _prepare(actor, plan):
    from palimpsest_hub.api.hub import _factory_or_503, _store_or_503
    from palimpsest_hub.services.base_migrations import prepare_launch
    from palimpsest_hub.services.devcontainer_binding import guard_runtime
    from palimpsest_hub.services.layer_compositions import prepare_launch as prepare_composition
    from palimpsest_hub.services.published_images import resolve_image

    action, settings, profile = plan["action"], plan["settings"], plan["profile_data"]
    cipher = await _cipher(settings, plan)
    if action == "create":
        command = plan["request_data"]["command"]
        plan["command"] = cipher.encrypt(_binding(plan, "command"), command)
    else:
        command = cipher.decrypt(_binding(plan, "command"), _json(plan["snapshot"].protected_command))
    spool = ReceiptSpool(_EVIDENCE_ROOT, MountBinding.load(NATIVE_SECRETS / "evidence/mount.json"))
    await run_blocking(spool.preflight)
    prepared = {"cipher": cipher, "command": command, "spool": spool, "published": None, "factory": None}
    async with _caller(actor, plan) as (current, conn):
        current = await _authorize(current, conn, plan)
        if action != "delete":
            factory, store = _factory_or_503(), _store_or_503()
            published = await resolve_image(factory, plan["image"], current)
            if (plan["manifest"] is not None and published["manifest_digest"] != plan["manifest"]) or (
                published["manifest"]["mode"],
                published["manifest"]["platform"],
            ) != ("oci-root", "linux/amd64"):
                raise reads._conflict()
            plan["manifest"] = published["manifest_digest"]
            _approval_source(profile, plan["approval"], plan["phase"], plan["manifest"])
            launch = {"phase": plan["phase"], "timeout": plan["timeout"]}
            await run_blocking(
                preflight.require,
                conn,
                current,
                _native_preflight_need(plan["approval"], launch, resuming=action == "resume"),
                interface=settings.os_interface,
                region_name=settings.os_region_name,
            )
            await run_blocking(_verify_published_storage, store, profile, published)
            native_delivery_preflight(
                native_image_projection(published["manifest"]),
                command,
                plan["phase"],
                plan["project"],
                dns=plan["preparation"]["dns"],
                storage=published["storage_binding"],
            )
            inputs = (
                await prepare_launch(factory, store, current, published),
                await prepare_composition(factory, store, current, published),
            )
            async with factory() as session:
                # Build audit values using the same read-only policy checks. Never flush the audit objects here.
                with session.no_autoflush:
                    await guard_runtime(session, plan["image"], plan["manifest"], current)
                    await _admit_launch(
                        session,
                        store,
                        current,
                        published,
                        plan["request_data"],
                        action="start" if action == "create" else "resume",
                        instance_id=plan["instance"],
                        prepared=inputs,
                    )
                    seal = (await session.execute(_PUBLICATION, plan)).one_or_none()
                    if seal is None or (
                        _json(seal.manifest_json),
                        _json(seal.storage_binding_json),
                        seal.visibility,
                        seal.project_id,
                        seal.created_by,
                    ) != (
                        published["manifest"],
                        published["storage_binding"],
                        published["visibility"],
                        published["project_id"],
                        published["created_by"],
                    ):
                        raise reads._conflict()
                    plan.update(
                        publication_sha=seal.publication_sha,
                        storage_sha=seal.storage_sha,
                        migration_sha=seal.migration_sha,
                        composition_sha=seal.composition_sha,
                        blobs=sorted({node["digest"] for node in published["nodes"]}),
                    )
                    for entry in session.new:
                        if isinstance(entry, MigrationAudit):
                            plan.update(migration_report=entry.report_digest, migration_reason=entry.reason)
                        elif isinstance(entry, CompositionAudit):
                            plan.update(composition_report=entry.report_digest, ack=entry.acknowledgement_digest)
            prepared.update(factory=factory, published=published)
            await run_blocking(_verify_provider, plan, prepared, conn, current, asyncio.get_running_loop())
    return prepared


async def _initial_reports(plan, actor):
    """Resolve pinned report metadata under the original response audience before admission."""
    source = plan if plan["action"] == "create" else plan["journal"]
    pins = {kind: source[f"{kind}_report"] for kind in ("migration", "composition") if source.get(f"{kind}_report")}
    if not pins:
        return {}
    from palimpsest_hub.api.hub import _factory_or_503
    from palimpsest_hub.services.published_images import resolve_image

    try:
        published = await resolve_image(_factory_or_503(), plan["image"], actor)
    except (HTTPException, SQLAlchemyError):
        return {}
    if published["manifest_digest"] != plan["manifest"]:
        return {}
    return {
        kind: report
        for kind, pin in pins.items()
        if isinstance(report := published.get(kind), dict) and report.get("report_digest") == pin
    }


async def mutate(settings, actor, action, background, *, identity=None, request=None):
    if not settings.palimpsest_hub_native_sql_enabled:
        raise reads.unavailable()
    original = {key: actor[key] for key in ("token", "project_id", "user_id") if key in actor}
    queued = False
    try:
        engine = native_engine(NATIVE_SECRETS / "sql/connection.conf", account=NATIVE_API)
    except _RUNTIME_FAILURES:
        raise reads.unavailable() from None
    try:
        async with engine.connect() as connection:
            result, plan = await _plan(connection, settings, actor, action, identity, request)
        if result is not None:
            return result
        plan["engine"] = engine
        prepared = await _prepare(actor, plan)
        reports = await _initial_reports(plan, actor)
        permit = plan.get("cleanup_permit")
        if permit is None:
            admission = await admit(engine, plan)
        else:
            admission = await claim_cleanup(
                engine,
                environment=plan["environment"],
                instance=plan["instance"],
                permit=permit["permit"],
                old_operation=permit["operation"],
                old_fence=permit["fence"],
                operation=plan["operation"],
                owner=plan["owner"],
                controller=plan["controller"],
                actor=plan["actor"],
                project=plan["project"],
                installation=plan["installation"],
                journal_digest="sha256:" + plan["journal_digest"],
                profile_digest=plan["profile_digest"],
                grant_digest=plan["grant_digest"],
            )
        if admission.verdict not in {"accepted", "replay"}:
            raise reads._conflict()
        if admission.verdict == "accepted":
            fence = ExecutorFence(
                plan["environment"],
                plan["operation"],
                admission.fence,
                plan["owner"],
                plan["controller"],
                plan["actor"],
                plan["project"],
            )
            prepared.update(plan=plan, original=original)
            response = admission.projection
            response.update(reports)
            if background is None:
                await _run(engine, fence, prepared)
            else:
                background.add_task(_run_and_close, engine, fence, prepared)
                queued = True
        else:
            async with engine.connect() as connection:
                await require_sql_authority(connection, settings, secrets_root=NATIVE_SECRETS)
                row = await reads._owned(connection, actor, admission.instance_id)
            response = await reads.project_for_actor(row, actor)
        if action == "resume":
            response["resume_request_id"] = request["request_id"]
        return response
    except (CloudEnvError, HubStoreError, NativeEvidenceError):
        raise reads._conflict() from None
    except (NativeStateError, SQLAlchemyError, OSError, ValueError, KeyError):
        raise reads.unavailable() from None
    finally:
        if not queued:
            await engine.dispose()


async def _run_and_close(engine, fence, prepared):
    try:
        await _run(engine, fence, prepared)
    finally:
        await engine.dispose()


class _SQLCloudEnv(_NativeNamespace, CloudEnv):
    def __init__(self, path, plan, prepared, conn, check_actor, engine, fence, loop):
        self.plan, self.prepared, self.engine, self.fence, self.loop = plan, prepared, engine, fence, loop
        self._native_authorize = check_actor
        self._native_capability_manager = None
        self._connection = conn
        self.native_environment_id = plan["environment"]
        self.native_allocation_deadline = None
        self.effect_sequence = 0
        self.blocked = False
        self.nonce_envelope = None
        facts, snapshot = plan["preparation"], plan["native_snapshot"]
        self.native_worker_port = (facts["worker_port_id"], facts["worker_fixed_address"])
        self.name = facts["cloud_environment"]
        self.directory = path
        self.known_hosts = path / "known_hosts"
        self.key_path = path / "worker.key"
        secret = NATIVE_SECRETS / "profiles" / plan["profile"] / plan["credential_generation"]
        self.secret = secret
        self.profile = plan["profile_data"] | {
            "ceph_conf_file": str(secret / "ceph.conf"),
            "ceph_keyring_file": str(secret / "issuer.keyring"),
        }
        self._write_private(self.known_hosts, "\n".join(facts["worker_host_keys"]) + "\n")
        key = private_bytes(secret / "worker-ssh.key")
        public_key = (
            load_ssh_private_key(key, password=None).public_key().public_bytes(Encoding.OpenSSH, PublicFormat.OpenSSH)
        )
        if public_key.split() != facts["worker_keypair"]["public_key"].encode().split()[:2]:
            raise CloudEnvError("worker SSH material differs from enrolled pin")
        self._write_private(self.key_path, key.decode("ascii"))
        grant = plan["approval"]
        prep = {
            key: facts[key]
            for key in (
                "remote",
                "service_unit",
                "source_digest",
                "package_sha256",
                "runtime_sha256",
                "probe_sha256",
                "probe_source_sha256",
                "probe_path",
                "probe_glibc_max",
                "worker_tls_fingerprints",
            )
        } | {
            "status": "prepared",
            "service_started": True,
            "config": {
                "dns": facts["dns"],
                "bundle_path": facts["bundle_path"],
                "runtime_script_path": facts["runtime_script_path"],
            },
        }
        prep_directory = path / "native"
        generation = "generation-" + facts["package_sha256"]
        if facts["remote"].endswith("/" + generation):
            prep_directory /= generation
        prep_directory.mkdir(mode=0o700, parents=True)
        prep["directory"] = str(prep_directory)
        scope = {"status": "confirmed", "project_id": plan["project"]}
        self.state = {
            "marker": snapshot.marker,
            "cloud": None,
            "user_id": plan["actor"],
            "project_id": plan["project"],
            "worker_ready": True,
            "worker_package_sha256": facts["package_sha256"],
            "network_id": facts["network_id"],
            "resources": {
                "servers": {"worker": scope | {"id": snapshot.worker_id, "address": facts["worker_address"]}},
                "security_groups": {"env": scope | {"id": facts["security_group_id"]}},
                "shares": {"layers": scope | {"id": plan["share"], "export": plan["export"]}},
                **plan.get("resources", {}),
            },
            "native": {
                "preparation": prep,
                "grants": {
                    grant["grant_id"]: {
                        "digest": plan["grant_digest"],
                        "used": {key: plan["usage"].get(key, 0) for key in grant["limits"]},
                        "gpu_seconds": plan["usage"].get("gpu_seconds", 0),
                    }
                },
                "runs": {},
            },
        }
        row = plan["snapshot"]
        self.native_original_grant_id = None if row is None else row.grant_id
        self.journal_digest = None if row is None else "sha256:" + plan["journal_digest"]
        if row is not None and "run" in plan["journal"]:
            run = dict(plan["journal"]["run"])
            run["command"] = prepared["command"]
            run["remote"] = facts["remote"] + "/" + plan["run"]
            self.nonce_envelope = _json(row.protected_nonce)
            run["nonce"] = prepared["cipher"].decrypt(_binding(plan, "correlation_nonce"), self.nonce_envelope)
            network = run.pop("network", None)
            carrier_digest = run.pop("carrier_digest", None)
            if prepared["published"] is not None:
                source = prepared["published"]
                image = native_image_projection(source["manifest"])
                run["plan"] = _native_plan(
                    image,
                    run["command"],
                    plan["phase"],
                    plan["project"],
                    plan["run"],
                    network,
                    source["storage_binding"],
                )
                run["plan"].update(carrier_digest=carrier_digest, server_id=run["server_id"])
                result = run.get("verified_result")
                if result and result.get("success") is True:
                    result["command"].update(
                        entrypoint=image["runtime"]["entrypoint"], argv=image["runtime"]["entrypoint"] + run["command"]
                    )
            else:
                run["plan"] = {"network": network}
            self.state["native"]["runs"][plan["run"]] = run

    def _invoke(self, coroutine):
        try:
            return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result()
        except BaseException:
            self.blocked = True
            raise

    def _authenticate(self, _cloud):
        self._require_live()
        self.native_authorize_image()

    def _require_live(self):
        if self.blocked:
            raise CloudEnvError("native SQL checkpoint or effect is uncertain; HOLD")

    def native_grant(self):
        return self.plan["approval"]

    def native_charge(self, grant, ledger, phase, seconds):
        if grant != self.plan["approval"] or phase != self.plan["phase"] or seconds != self.plan["timeout"]:
            raise CloudEnvError("native execution differs from the acknowledged grant debit")
        # SQL, not the standalone ledger, charged this run before the executor was created.

    def native_cpu_gate(self, grant):
        return grant == self.plan["approval"] and self.plan.get("cpu_gate") is True

    def _checked_signer(self):
        public = private_bytes(self.secret / "ca.pem")
        private = private_bytes(self.secret / "ca.key")
        try:
            cert = x509.load_pem_x509_certificate(public)
            key = load_pem_private_key(private, password=None)
            now = datetime.now(UTC)
            minimum = max(
                now + timedelta(hours=48), datetime.fromtimestamp(self.plan["approval"]["cleanup_expires_unix"], UTC)
            )
            encoding = (Encoding.DER, PublicFormat.SubjectPublicKeyInfo)
            if (
                cert.fingerprint(hashes.SHA256()).hex() != self.plan["preparation"]["worker_tls_fingerprints"]["ca.pem"]
                or not cert.extensions.get_extension_for_class(x509.BasicConstraints).value.ca
                or cert.public_key().public_bytes(*encoding) != key.public_key().public_bytes(*encoding)
                or not cert.not_valid_before_utc <= now < minimum < cert.not_valid_after_utc
                or cert.not_valid_after_utc - cert.not_valid_before_utc > timedelta(days=30)
            ):
                raise ValueError
        except (ValueError, TypeError, x509.ExtensionNotFound):
            raise CloudEnvError(
                "native signing CA differs from the enrolled certificate, key or validity window"
            ) from None
        return public, private

    def verify_signer(self):
        self._checked_signer()

    def native_stage_ca(self, directory):
        paths = []
        for name, data in zip(("ca.pem", "ca.key"), self._checked_signer(), strict=True):
            destination = directory / name
            self._write_private(destination, data.decode("ascii"))
            paths.append(destination)
        return tuple(paths)

    def native_effect(self, action, facts, call, *, absence=False):
        self._require_live()
        self.native_authorize_image()
        spool = self.prepared["spool"]
        self.effect_sequence += 1
        sequence = self.effect_sequence
        binding = digest({"action": action, "run": self.plan["run"], "facts": facts})
        key = digest({"operation": self.fence.operation, "action": action, "binding": binding})
        try:
            spool.preflight()
            self._invoke(
                transition(
                    self.engine,
                    self.fence,
                    "arm",
                    sequence=sequence,
                    action=action,
                    binding=binding,
                    key=key,
                    resource=facts.get("resource_id")
                    if action in {"nova-delete", "volume-delete", "port-delete", "image-delete"}
                    else None,
                )
            )
            spool.preflight()
            self.native_authorize_image()
            result = call()
            resource = getattr(result, "id", None) or facts.get("resource_id")
            if resource is not None:
                try:
                    resource = str(UUID(resource))
                except ValueError:
                    resource = None  # Non-UUID worker/Ceph identity remains in the exact hashed binding.
            request_id = getattr(result, "request_id", None)
            if not isinstance(request_id, str) or not re.fullmatch(
                r"(?:req-)?[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", request_id
            ):
                request_id = None
            receipt = spool.record(
                EffectReceipt(
                    self.plan["installation"],
                    self.fence.environment,
                    self.fence.operation,
                    self.fence.fence,
                    sequence,
                    self.fence.controller,
                    binding,
                    request_id,
                    resource,
                    "absent" if absence else "assigned" if resource else "confirmed",
                )
            )
            self._invoke(
                transition(
                    self.engine,
                    self.fence,
                    "checkpoint",
                    sequence=sequence,
                    binding=binding,
                    key=key,
                    resource=resource,
                    receipt=receipt,
                    result_state="absent" if absence else "confirmed",
                )
            )
            return result
        except BaseException:
            self.blocked = True
            raise

    def _checkpoint(self, resource=None):
        self._require_live()
        plan = self.plan
        run = self.state["native"]["runs"].get(plan["run"])
        journal = self.journal
        if run is not None:
            safe_run = {key: run[key] for key in _RUN_FIELDS if key in run}
            if "qcow2" in run:
                safe_run["qcow2"] = {key: run["qcow2"][key] for key in ("sha256", "sha512", "size")}
            if "plan" in run:
                safe_run.update(network=run["plan"]["network"], carrier_digest=run["plan"].get("carrier_digest"))
            if plan["action"] == "delete":
                if "verified_result" in journal:
                    safe_run["verified_result"] = journal["verified_result"]
            elif "verified_result" in run and NativeCloud._successful(run, run["verified_result"]):
                proof = run["verified_result"]
                result = _result_projection(proof) | {
                    key: proof[key] for key in ("schema", "run_id", "server_id", "success")
                }
                result["root"]["mountinfo"] = {
                    key: proof["root"]["mountinfo"][key] for key in ("id", "target", "fstype")
                }
                if plan["phase"] == "gpu":
                    result["gpu"]["pci"] = True  # Full original result was verified before this scoped proof stamp.
                safe_run["verified_result"] = result
                journal["verified_result"] = result
            else:
                journal.pop("verified_result", None)
            if "nonce" in run and self.nonce_envelope is None:
                self.nonce_envelope = self.prepared["cipher"].encrypt(_binding(plan, "correlation_nonce"), run["nonce"])
            if run.get("allocation_deadline") is not None:
                journal["allocation_deadline"] = run["allocation_deadline"]
            journal["run"] = safe_run
            if run.get("server_id"):
                journal["server_id"] = run["server_id"]
        self.journal_digest = self._invoke(
            save_run(self.engine, self.fence, plan["run"], journal, self.nonce_envelope, resource)
        )

    def save(self):
        self._checkpoint()

    def _resource(self, kind, role, value, state):
        if role != self.plan["run"] or kind not in _RESOURCE_FIELDS:
            raise CloudEnvError("native runtime cannot change enrolled preparation resources")
        evidence = {key: value[key] for key in ("id", "project_id", "status", *_RESOURCE_FIELDS[kind]) if key in value}
        if kind in {"native_volumes", "native_servers", "native_images"} and "metadata" in value:
            evidence["metadata"] = {key: val for key, val in value["metadata"].items() if key.startswith("palimpsest_")}
        self._checkpoint((kind, state, evidence.get("id"), evidence))

    def record(self, kind, role, value):
        self.state["resources"].setdefault(kind, {})[role] = value
        self._resource(kind, role, value, _RESOURCE_STATES[value["status"]])
        return value

    def forget(self, kind, role, *, absent=True):
        value = self.resource(kind, role)
        if not absent or value is None:
            raise CloudEnvError("native resource absence has no exact prior intent")
        self._resource(kind, role, value, "absent")
        del self.state["resources"][kind][role]


def _verify_recovery_absence(cloud, plan):
    recovery = plan["approval"].get("recovery")
    if recovery is None:
        return
    env = cloud.env
    address = cloud._worker()
    getters = {
        "native_servers": env.conn.compute.get_server,
        "native_ports": env.conn.network.get_port,
        "native_images": env.conn.image.get_image,
        "native_volumes": env.conn.block_storage.get_volume,
    }
    for row in plan["recovery_absence"]:
        evidence, kind, identity = row["evidence"], row["kind"], row["provider_id"]
        if evidence.get("id") != identity:
            raise CloudEnvError("native recovery resource evidence differs from the exact recorded identity")
        if kind in getters:
            if identity is None or env._get(getters[kind], str(UUID(identity))) is not None:
                raise CloudEnvError("native recovery resource absence is not confirmed")
        elif kind == "access_rules":
            if evidence.get("provider") == "ceph-namespace-v1":
                env.native_ceph_absent(evidence)
            else:
                share = env._confirmed("shares", "layers")
                if evidence.get("share_id") != share["id"]:
                    raise CloudEnvError("native recovery historical share binding differs")
                env._owned(env.conn.shared_file_system.get_share(share["id"]))
                if any(
                    rule.id == identity or rule.access_to == evidence["access_to"]
                    for rule in env.conn.shared_file_system.access_rules(share["id"])
                ):
                    raise CloudEnvError("native recovery Manila consumer still exists")
        elif kind == "native_ssh_keys":
            if evidence.get("worker_id") != plan["native_snapshot"].worker_id or not isinstance(
                evidence.get("line"), str
            ):
                raise CloudEnvError("native recovery SSH absence has no exact worker/key binding")
            script = (
                "import os,stat,sys; p='/home/ubuntu/.ssh/authorized_keys'; "
                "f=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK); "
                "s=os.fstat(f); assert stat.S_ISREG(s.st_mode) and s.st_uid==os.getuid() and s.st_nlink==1; "
                "d=os.read(f,1048577); assert len(d)<=1048576 and s.st_size==len(d); "
                "assert sys.stdin.buffer.read(8193) not in d.splitlines()"
            )
            cloud._ssh(address, "python3 -I -c " + shlex.quote(script), input=evidence["line"].encode())
        else:
            raise CloudEnvError("native recovery cannot prove absence for an unrecognized resource")
    for role in recovery["runs"]:
        if not re.fullmatch(r"native-[0-9a-f]{32}", role):
            raise CloudEnvError("native recovery run identity is malformed")
        script = (
            "import json,os,stat,sys; scratch,enrollment,run=sys.argv[1:]; "
            "assert not os.path.lexists(scratch); "
            "sys.exit(0) if not os.path.lexists(enrollment) else None; "
            "f=os.open(enrollment,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK); "
            "s=os.fstat(f); assert stat.S_ISREG(s.st_mode) and s.st_uid==0 and s.st_nlink==1 and s.st_size<=1048576; "
            "v=json.loads(os.read(f,1048577)); assert v['run_id']==run and v['revoked'] is True"
        )
        cloud._ssh(
            address,
            "sudo python3 -I -c "
            + shlex.join(
                [
                    script,
                    cloud.remote + "/" + role,
                    cloud.remote + "/enrollments/" + role + ".json",
                    role,
                ]
            ),
        )


def _verify_provider(plan, prepared, conn, actor, loop):
    with tempfile.TemporaryDirectory(prefix="plm-native-preflight-", dir=_SCRATCH) as path:

        def authorize():
            asyncio.run_coroutine_threadsafe(_authorize(actor, conn, plan, prepared), loop).result()

        env = _SQLCloudEnv(Path(path), plan, prepared, conn, authorize, None, None, loop)
        cloud = NativeCloud(env)
        published = prepared["published"]
        _select_published(env, env.profile, plan["approval"], published)
        address = cloud._worker()
        if plan["action"] == "create":
            env.verify_signer()
            cloud._verify_worker_tls(
                address, max(int(time.time()) + 48 * 3600, plan["approval"]["cleanup_expires_unix"])
            )
            _verify_recovery_absence(cloud, plan)
        cloud._worker_port()
        if plan["action"] == "resume":
            cloud.verify_retained_resume(
                grant_path=None,
                image=native_image_projection(published["manifest"]),
                run_id=plan["run"],
                server_id=plan["snapshot"].server_id,
                request_id=plan["request"],
                approval_digest=plan["grant_digest"],
            )


def _execute(engine, fence, prepared, actor, conn, loop):
    plan = prepared["plan"]
    with tempfile.TemporaryDirectory(prefix="plm-native-", dir=_SCRATCH) as path:

        def authorize():
            asyncio.run_coroutine_threadsafe(_authorize(actor, conn, plan, prepared), loop).result()

        env = _SQLCloudEnv(Path(path), plan, prepared, conn, authorize, engine, fence, loop)
        env.journal = (
            dict(plan["journal"])
            if plan["journal"]
            else {
                "phase": plan["phase"],
                "timeout": plan["timeout"],
                "journal_epoch": plan["epoch"],
                "allocation_deadline": prepared["allocation_deadline"],
            }
        )
        env.native_allocation_deadline = int(env.journal["allocation_deadline"])
        cloud = NativeCloud(env)
        grant_path = None  # SQL grant hook is the only authority; no file is materialized.
        action = plan["action"]
        if action == "delete":
            result = cloud.cleanup(grant_path=grant_path, run_id=plan["run"])
        else:
            published = prepared["published"]
            _select_published(env, env.profile, plan["approval"], published)
            image = native_image_projection(published["manifest"])
            if action == "resume":
                result = cloud.resume_retained(
                    grant_path=grant_path,
                    image=image,
                    run_id=plan["run"],
                    server_id=plan["snapshot"].server_id,
                    request_id=plan["request"],
                    approval_digest=plan["grant_digest"],
                )
            else:
                env.verify_signer()
                _verify_recovery_absence(cloud, plan)
                result = cloud.run(
                    grant_path=grant_path,
                    image=image,
                    run_id=plan["run"],
                    phase=plan["phase"],
                    timeout=plan["timeout"],
                    command=prepared["command"],
                    keep=plan["keep"],
                )
        if env.blocked or env.state["native"].get("transport_holds") or result["status"] not in {"retained", "cleaned"}:
            raise CloudEnvError("native provider outcome is uncertain; HOLD")
        if result["status"] == "retained":
            return TerminalOutcome("retained", server_id=result["server_id"], evidence_digest=env.journal_digest)
        if action == "delete" or result.get("outcome") == "success":
            return TerminalOutcome("deleted", evidence_digest=env.journal_digest)
        return TerminalOutcome("error", error_code="native_execution_failed", evidence_digest=env.journal_digest)


async def _run(engine, fence, prepared):
    try:
        await transition(engine, fence, "claim")
    except (NativeStateError, SQLAlchemyError):
        # A stale/duplicate or unacknowledged claim must never dispatch or change another executor's state.
        return
    plan = prepared["plan"]
    try:
        async with engine.connect() as connection:
            authority = await require_sql_authority(connection, plan["settings"], secrets_root=NATIVE_SECRETS)
            if authority != (plan["installation"], plan["authority_epoch"]):
                raise NativeStateError("native SQL authority changed after admission")
            row = await reads._owned(connection, prepared["original"], plan["instance"])
            plan["journal"] = _json(row.sql_journal_json)
            prepared["allocation_deadline"] = plan["journal"]["allocation_deadline"]
        async with _caller(prepared["original"], plan) as (actor, conn):
            await _authorize(actor, conn, plan, prepared)
            outcome = await run_blocking(_execute, engine, fence, prepared, actor, conn, asyncio.get_running_loop())
    except asyncio.CancelledError:
        # run_blocking drains an already running thread. Its SQL fence remains if this commit fails.
        with suppress(NativeStateError, SQLAlchemyError):
            await transition(engine, fence, "hold")
        raise
    except Exception:
        with suppress(NativeStateError, SQLAlchemyError):
            await transition(engine, fence, "hold")
        return
    try:
        await settle_operation(engine, fence, outcome)
    except UnknownNativeCommit:
        # Never submit a second terminal mutation after unknown acknowledgement.
        return
    except _RUNTIME_FAILURES:
        with suppress(NativeStateError, SQLAlchemyError):
            await transition(engine, fence, "hold")
