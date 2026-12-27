from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
from collections import defaultdict, deque
from collections.abc import Sequence
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from pathlib import Path

from fastapi import HTTPException
from palimpsest_local.image_manifest import normalize_manifest
from sqlalchemy import JSON, MetaData, Table, func, inspect, select, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import NoSuchTableError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

# Keep the complete destination metadata available to offline migration callers.
from palimpsest_hub import git_models, image_key_models, image_models, instance_models, native_models  # noqa: F401
from palimpsest_hub.config import validate_keystone_id
from palimpsest_hub.devcontainer_volume_models import (
    ATTACHMENT_TABLE,
    EFFECT_TABLE,
    LAUNCH_TABLE,
    QUOTA_TABLE,
    VOLUME_TABLE,
    VOLUME_TABLES,
)
from palimpsest_hub.image_key_models import IMAGE_ACTIONS, MAX_EXPIRY_DAYS
from palimpsest_hub.image_models import LEGACY_JOB_VISIBILITY
from palimpsest_hub.migration_models import (
    ATTEMPT_TABLE,
    AUDIT_TABLE,
    CHECK_TABLE,
    COMPOSITION_AUDIT_TABLE,
    COMPOSITION_RECORD_TABLE,
    COMPOSITION_TABLES,
    MIGRATION_TABLES,
    ORIGIN_TABLE,
    RECORD_TABLE,
)
from palimpsest_hub.models import Base
from palimpsest_hub.ordinary_copy_drain import sql_endpoint
from palimpsest_hub.services.image_quota import LIMIT_FIELDS, MAX_BIGINT, SUBJECT_KINDS, TIERS, VISIBILITIES, scope_of
from palimpsest_hub.services.native_state_connection import (
    NATIVE_INSPECTOR,
    NATIVE_PROBE,
    NATIVE_PROBE_PROTOCOL,
    NativeStateError,
)
from palimpsest_hub.services.published_images import normalize_source_closure

_JOB_SIZES = "palimpsest_hub_image_job_sizes"
_TABLES = (
    "palimpsest_hub_layers",
    "palimpsest_hub_layer_access",
    "palimpsest_hub_uploads",
    "palimpsest_image_exports",
    "palimpsest_image_export_delegations",
    "palimpsest_hub_builds",
    "palimpsest_worker_claims",
    "palimpsest_hub_build_contexts",
    "palimpsest_hub_git_links",
    "palimpsest_hub_git_contexts",
    "palimpsest_hub_image_jobs",
    _JOB_SIZES,
    "palimpsest_hub_publication_payloads",
    "palimpsest_hub_layer_nodes",
    "palimpsest_hub_published_images",
    "palimpsest_hub_image_memberships",
    "palimpsest_hub_image_source_blobs",
    "palimpsest_hub_image_quota_policies",
    "palimpsest_hub_image_quota_tiers",
    "palimpsest_hub_image_quota_overrides",
    ORIGIN_TABLE,
    CHECK_TABLE,
    ATTEMPT_TABLE,
    RECORD_TABLE,
    AUDIT_TABLE,
    COMPOSITION_RECORD_TABLE,
    COMPOSITION_AUDIT_TABLE,
    "palimpsest_hub_instances",
    "palimpsest_hub_instance_lifecycle",
    *VOLUME_TABLES,
    "palimpsest_runtime_blob_references",
    "palimpsest_package_namespaces",
    "palimpsest_packages",
    "palimpsest_package_keys",
    "palimpsest_package_versions",
    "palimpsest_package_blob_references",
    "palimpsest_package_tags",
    "palimpsest_package_uploads",
    "palimpsest_package_caches",
    "palimpsest_image_keys",
)
# The original policy/tier pair is atomic; the later append-only override table is optional on old sources.
_QUOTA_PREFIX = "palimpsest_hub_image_quota_"
_QUOTA_TABLES = frozenset({_QUOTA_PREFIX + "policies", _QUOTA_PREFIX + "tiers"})
_OVERRIDES = _QUOTA_PREFIX + "overrides"
_IMAGE_KEYS = "palimpsest_image_keys"
_HEX32 = re.compile(r"[0-9a-f]{32}", re.ASCII)
_HEX64 = re.compile(r"[0-9a-f]{64}", re.ASCII)
_KEY_NAME = re.compile(r"[^\x00-\x1f\x7f]{1,128}")
_SOURCE_BLOBS = "palimpsest_hub_image_source_blobs"
_SOURCE_FIELDS = {"role": "role", "digest": "blob_digest", "size_bytes": "size_bytes", "ordinal": "ordinal"}
_HISTORICAL_NATIVE_TABLES = ("palimpsest_native_instances", "palimpsest_native_resume_requests")


class MigrationError(RuntimeError):
    pass


_COPY_URL_OPTIONS = frozenset(
    {
        "charset",
        "connect_timeout",
        "read_timeout",
        "write_timeout",
        "ssl_ca",
        "ssl_capath",
        "ssl_cert",
        "ssl_key",
        "ssl_cipher",
        "ssl_check_hostname",
    }
)


def _validate_copy_urls(*addresses: URL | str | None) -> None:
    # SQLAlchemy forwards query options to the driver, which can override the
    # URI authority or execute initialization SQL before preflight.
    for address in addresses:
        if address is not None:
            url = make_url(address)
            if url.get_backend_name() in {"mysql", "mariadb"} and not url.query.keys() <= _COPY_URL_OPTIONS:
                raise MigrationError("unsupported MariaDB copy URL options; use only TLS, charset or timeout options")


async def _require_no_native_state(
    connection: AsyncConnection, inspector_url: str | None, *, destination: bool = False
) -> None:
    """Require positive emptiness without loading legacy or native payload columns."""
    if connection.dialect.name == "sqlite":
        if inspector_url is not None:
            raise MigrationError("SQLite native preflight does not take a migration-inspector identity")
        # SQLite has no separate native SQL schema.
        names = set(await connection.run_sync(lambda sync: inspect(sync).get_table_names()))
        if any(name.startswith("palimpsest_native_") and name not in _HISTORICAL_NATIVE_TABLES for name in names):
            raise MigrationError("unrecognized native state in SQLite database")
        for name in _HISTORICAL_NATIVE_TABLES:
            if name in names and (await connection.execute(text(f"SELECT 1 FROM {name} LIMIT 1"))).first():
                raise MigrationError("database contains historical native state; native-aware migration required")
        return
    if connection.dialect.name not in {"mysql", "mariadb"} or not inspector_url:
        raise MigrationError("database copy requires a separate native migration-inspector identity")
    target, inspector = connection.engine.url, make_url(inspector_url)
    _validate_copy_urls(inspector)
    if (
        target.database is None
        or inspector.username != NATIVE_INSPECTOR
        or inspector.username == target.username
        or (target.drivername, target.host, target.port, target.database)
        != (inspector.drivername, inspector.host, inspector.port, inspector.database)
    ):
        raise MigrationError("native migration-inspector identity does not bind the exact database endpoint")
    engine = create_async_engine(inspector, hide_parameters=True)
    identity = text("SELECT DATABASE(), @@hostname, @@port, @@server_id")
    try:
        async with engine.connect() as probe:
            if (await connection.execute(identity)).one() != (await probe.execute(identity)).one():
                raise MigrationError("native migration-inspector reached another database server")
            row = (await probe.execute(text(f"CALL {NATIVE_PROBE}()"))).one()
            if len(row) != 7 or row[:3] != (NATIVE_PROBE_PROTOCOL, target.database, "empty"):
                raise MigrationError("native state is not proven empty; native-aware migration required")
            if row[3] != "source-and-destination" and not (destination and row[3] == "destination-only"):
                raise MigrationError("native migration-inspector scope does not allow this copy direction")
            if row[3] == "destination-only" or row[4:] != (None, None, None):
                try:
                    host, port = sql_endpoint(target.host, target.port)
                except NativeStateError:
                    raise MigrationError("copy URL does not match the reviewed SQL writer endpoint") from None
                if row[4:] != (host, port, target.username):
                    raise MigrationError("copy URL does not match the reviewed SQL writer endpoint")
    except SQLAlchemyError:
        raise MigrationError("native migration-inspector visibility is unavailable") from None
    finally:
        await engine.dispose()


async def _reflect(connection: AsyncConnection, table_name: str) -> Table:
    def reflect(sync_connection) -> Table:
        metadata = MetaData()
        return Table(table_name, metadata, autoload_with=sync_connection)

    return await connection.run_sync(reflect)


async def _row_count(connection: AsyncConnection, table: Table) -> int:
    return int((await connection.scalar(select(func.count()).select_from(table))) or 0)


def _ordered_layer_nodes(rows: list[dict]) -> list[dict]:
    """Insert parents before children without trusting database scan order."""
    nodes = {(row["project_id"], row["id"]): row for row in rows}
    children = defaultdict(list)
    ready = deque()
    for key, row in nodes.items():
        parent = row["parent_id"]
        if parent is None:
            ready.append(key)
        else:
            parent_key = (row["project_id"], parent)
            if parent_key not in nodes:
                raise MigrationError("source logical layer parent is missing")
            children[parent_key].append(key)
    ordered = []
    while ready:
        key = ready.popleft()
        ordered.append(nodes[key])
        ready.extend(children[key])
    if len(ordered) != len(rows):
        raise MigrationError("source logical layer graph is cyclic or duplicated")
    return ordered


def _reviewed_image_rows(table: Table, rows: list[dict], mapping: list[dict], used: set[int]) -> list[dict]:
    """Apply only reviewed exact-source-PK ACL facts, never infer an author.

    Mapping JSON is a list of {"table": <name>, "key": {<source PK>: <value>},
    "values": {"created_by": <proven user>}} records. For an intermediate
    publication schema, visibility and reuse_projects_json may also be supplied.
    Known source facts cannot be overwritten; null/blank creators are unknown.
    Context creators without this evidence require explicit operator quarantine.
    """
    allowed = {
        "palimpsest_hub_build_contexts": {"created_by"},
        "palimpsest_hub_publication_payloads": {"created_by"},
        "palimpsest_hub_image_jobs": set(),
        "palimpsest_hub_published_images": {"created_by", "visibility"},
        "palimpsest_hub_image_memberships": {"reuse_projects_json"},
    }
    if table.name not in allowed:
        return rows
    primary = {column.name for column in table.primary_key}
    for index, entry in enumerate(mapping):
        if entry["table"] != table.name:
            continue
        if not primary or set(entry["key"]) != primary:
            raise MigrationError("reviewed mapping must identify the complete exact source primary key")
        if not entry["values"] or not set(entry["values"]).issubset(allowed[table.name]):
            raise MigrationError("reviewed mapping contains unsupported ACL values")
        matches = [row for row in rows if all(row.get(key) == value for key, value in entry["key"].items())]
        if len(matches) != 1:
            raise MigrationError("reviewed mapping must match exactly one source row")
        row = matches[0]
        for key, value in entry["values"].items():
            current = row.get(key)
            unknown_creator = key == "created_by" and isinstance(current, str) and not current.strip()
            if current is not None and not unknown_creator:
                raise MigrationError("reviewed mapping cannot overwrite a known source fact")
            if key == "created_by" and (not isinstance(value, str) or not value.strip() or len(value) > 128):
                raise MigrationError("reviewed mapping creator must be a nonempty bounded user identity")
            if key == "visibility" and (not isinstance(value, str) or value not in {"private", "internal", "public"}):
                raise MigrationError("reviewed mapping visibility is invalid")
            if key == "reuse_projects_json" and (
                not isinstance(value, list)
                or any(not isinstance(project, str) or not project.strip() or len(project) > 64 for project in value)
            ):
                raise MigrationError("reviewed mapping reuse ceilings are invalid")
            row[key] = value
        used.add(index)
    for row in rows:
        # Pre-publication jobs were project-wide execution receipts, including
        # legitimate null creators. Do not turn them into private/catalog images.
        if table.name == "palimpsest_hub_image_jobs":
            if "visibility" not in table.c:
                row["visibility"] = LEGACY_JOB_VISIBILITY
            elif row.get("visibility") not in {"private", "internal", "public"}:
                raise MigrationError("source image-job visibility is invalid")
            continue
        if table.name in {
            "palimpsest_hub_build_contexts",
            "palimpsest_hub_publication_payloads",
            "palimpsest_hub_published_images",
        }:
            creator = row.get("created_by")
            if not isinstance(creator, str) or not creator.strip() or len(creator) > 128:
                raise MigrationError(
                    "legacy image creator requires a reviewed exact-row mapping or operator quarantine"
                )
        if table.name == "palimpsest_hub_published_images" and row.get("visibility") not in {
            "private",
            "internal",
            "public",
        }:
            raise MigrationError("legacy image visibility requires a reviewed exact-row mapping")
        if table.name == "palimpsest_hub_image_memberships":
            ceilings = row.get("reuse_projects_json")
            if isinstance(ceilings, str):
                # MariaDB reflects its JSON alias as LONGTEXT. Validate decoded
                # policy facts, then bind for the destination's actual SQL type.
                try:
                    ceilings = json.loads(ceilings)
                except json.JSONDecodeError:
                    raise MigrationError("source image reuse ceilings are invalid JSON") from None
            if not isinstance(ceilings, list) or any(
                not isinstance(project, str) or not project.strip() or len(project) > 64 for project in ceilings
            ):
                raise MigrationError("legacy image reuse ceilings require a reviewed exact-row mapping")
            row["reuse_projects_json"] = ceilings
    return rows


def _limit_valid(value) -> bool:
    return value is None or (type(value) is int and 0 <= value <= MAX_BIGINT)


def _validate_quota_rows(table_name: str, rows: list[dict], table: Table) -> None:
    """Copy policy data verbatim, never a value the Hub itself would refuse to store."""
    for row in rows:
        if table_name == "palimpsest_hub_image_quota_policies":
            if "max_source_bytes" not in table.c:
                # Pre-source-cap policy rows: the owner rule seeds the source cap equal to the chain cap.
                row["max_source_bytes"] = row.get("max_chain_bytes")
            valid = (
                row.get("tier") in TIERS
                and row.get("visibility") in VISIBILITIES
                and _limit_valid(row.get("max_images"))
                and _limit_valid(row.get("max_chain_bytes"))
                and _limit_valid(row.get("max_source_bytes"))
                and (
                    row.get("updated_by") is None or (isinstance(row["updated_by"], str) and row["updated_by"].strip())
                )
            )
        else:
            subject = row.get("subject_id")
            try:
                validate_keystone_id(subject)
            except ValueError:
                subject = None
            valid = (
                row.get("subject_kind") in SUBJECT_KINDS
                and subject is not None
                and row.get("tier") in TIERS
                and isinstance(row.get("updated_by"), str)
                and row["updated_by"].strip()
            )
        if not valid:
            raise MigrationError(f"source {table_name} row is invalid; correct it in the source before migrating")


def _validate_override_rows(rows: list[dict]) -> None:
    previous = {}
    for row in sorted(
        rows,
        key=lambda item: (
            str(item.get("subject_kind")),
            str(item.get("subject_id")),
            str(item.get("visibility")),
            item.get("revision") if type(item.get("revision")) is int else 0,
        ),
    ):
        for field in ("old_limits", "new_limits"):
            if isinstance(row.get(field), str):
                # MariaDB reflects JSON aliases as LONGTEXT; validate decoded values.
                try:
                    row[field] = json.loads(row[field])
                except (ValueError, RecursionError):
                    raise MigrationError("source quota override limits are invalid JSON") from None
        try:
            validate_keystone_id(row.get("subject_id"))
            validate_keystone_id(row.get("updated_by"))
        except ValueError:
            raise MigrationError("source quota override identity is invalid") from None
        visibility = row.get("visibility")
        key = (row.get("subject_kind"), row["subject_id"], visibility)
        revision, old = previous.get(key, (0, None))
        valid_limits = all(
            limits is None
            or (
                isinstance(limits, dict)
                and set(limits) == set(LIMIT_FIELDS)
                and all(_limit_valid(value) for value in limits.values())
            )
            for limits in (row.get("old_limits"), row.get("new_limits"))
        )
        if (
            visibility not in VISIBILITIES
            or key[0] != scope_of(visibility)
            or type(row.get("revision")) is not int
            or row["revision"] != revision + 1
            or not valid_limits
            or row.get("old_limits") != old
            or not isinstance(row.get("updated_at"), datetime)
        ):
            raise MigrationError("source quota override history is invalid")
        previous[key] = (row["revision"], row["new_limits"])


def _validate_source_blob_rows(rows: list[dict], published: dict[str, dict]) -> None:
    """Each image's closure must be one the Hub itself would accept for that image."""
    closures: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        image = published.get(row.get("image_id"))
        if image is None or row.get("project_id") != image["project_id"]:
            raise MigrationError(f"source {_SOURCE_BLOBS} row has no matching published image")
        closures[row["image_id"]].append({key: row.get(column) for key, column in _SOURCE_FIELDS.items()})
    for image_id, items in closures.items():
        manifest = published[image_id]["manifest_json"]
        if isinstance(manifest, str):
            try:
                manifest = json.loads(manifest)
            except json.JSONDecodeError:
                manifest = None
        try:
            if normalize_source_closure(items, normalize_manifest(manifest)) is None:
                raise ValueError
        except (HTTPException, ValueError, TypeError, KeyError):
            raise MigrationError(
                f"source {_SOURCE_BLOBS} closure is invalid; correct it in the source before migrating"
            ) from None


def _image_key_valid(row: dict) -> bool:
    """Exactly the state the Hub can issue: hash only, bounded lifetime, exact owner ids."""
    try:
        validate_keystone_id(row.get("project_id"))
        validate_keystone_id(row.get("owner_user_id"))
    except ValueError:
        return False
    created, expires = row.get("created_at"), row.get("expires_at")
    actions = row.get("actions")
    if not (
        isinstance(row.get("id"), str)
        and _HEX32.fullmatch(row["id"])
        and isinstance(row.get("secret_hash"), str)
        and _HEX64.fullmatch(row["secret_hash"])
        and isinstance(row.get("name"), str)
        and _KEY_NAME.fullmatch(row["name"])
        and isinstance(actions, list)
        and actions
        and len(set(actions)) == len(actions)
        and all(isinstance(action, str) for action in actions)
        and set(actions) <= IMAGE_ACTIONS
        and isinstance(created, datetime)
        and isinstance(expires, datetime)
        and created < expires <= created + timedelta(days=MAX_EXPIRY_DAYS)
    ):
        return False
    # Revocation and last use are preserved verbatim; they never predate issuance.
    return all(
        row.get(field) is None or (isinstance(row[field], datetime) and row[field] >= created)
        for field in ("revoked_at", "last_used_at")
    )


def _validate_image_key_rows(rows: list[dict]) -> None:
    if any(not _image_key_valid(row) for row in rows):
        raise MigrationError(f"source {_IMAGE_KEYS} row is invalid; correct it in the source before migrating")


def _validate_volume_bindings(planned: list[tuple[Table, list[dict]]]) -> None:
    """Check all exact account bindings even when the source did not enforce foreign keys."""
    data = {table.name: rows for table, rows in planned}
    if not any(data.get(name) for name in VOLUME_TABLES):
        return
    instances = {row["id"]: row for row in data.get("palimpsest_hub_instances", ())}
    launches = {row["id"]: row for row in data.get(LAUNCH_TABLE, ())}
    volumes = {row["id"]: row for row in data.get(VOLUME_TABLE, ())}
    attachments = {(row["instance_id"], row["volume_id"]): row for row in data.get(ATTACHMENT_TABLE, ())}

    def owned(row, target):
        if (
            target is None
            or row["project_id"] != target["project_id"]
            or row["owner_user_id"] != target.get("owner_user_id", target.get("created_by"))
        ):
            raise MigrationError("source managed volume ledger has an inconsistent exact owner binding")
        return target

    for row in volumes.values():
        if row["launch_id"] is not None:
            owned(row, launches.get(row["launch_id"]))
    for row in attachments.values():
        instance = owned(row, instances.get(row["instance_id"]))
        launch = owned(row, launches.get(row["launch_id"]))
        volume = owned(row, volumes.get(row["volume_id"]))
        spec = instance["spec_json"]
        if isinstance(spec, str):
            try:
                spec = json.loads(spec)
            except ValueError:
                raise MigrationError("source managed volume instance has invalid spec JSON") from None
        if (
            instance["request_id"] != launch["request_id"]
            or instance["request_digest"] != launch["instance_request_digest"]
            or not isinstance(spec, dict)
            or spec.get("image_job_id") != launch["job_id"]
        ):
            raise MigrationError("source managed volume attachment does not bind the exact instance request")
        mounts = launch["mounts"]
        ordinal = row["ordinal"]
        if not isinstance(mounts, list) or type(ordinal) is not int or not 0 <= ordinal < len(mounts):
            raise MigrationError("source managed volume attachment does not bind the sealed mount slot")
        mount = mounts[ordinal]
        if (
            not isinstance(mount, dict)
            or mount.get("source") != row["alias"]
            or mount.get("target") != row["target"]
            or type(mount.get("readonly")) is not bool
            or row["mode"] != ("ro" if mount["readonly"] else "rw")
        ):
            raise MigrationError("source managed volume attachment does not bind the sealed mount slot")
        selectors = launch["selectors"]
        selector = selectors.get(row["alias"]) if isinstance(selectors, dict) else None
        if not isinstance(selector, dict):
            raise MigrationError("source managed volume attachment has no sealed selector")
        if selector.keys() == {"create"}:
            if (
                volume["origin"] != "hub-created"
                or volume["launch_id"] != launch["id"]
                or volume["create_alias"] != row["alias"]
            ):
                raise MigrationError("source managed volume attachment does not bind the sealed creation slot")
        else:
            selected = volume["provider_id"] if volume["backend"] == "cinder" else volume["id"]
            if selector.keys() != {"volume_id"} or selected is None or selected != selector["volume_id"]:
                raise MigrationError("source managed volume attachment does not bind the sealed existing volume")
    for row in data.get(QUOTA_TABLE, ()):
        volume = owned(row, volumes.get(row["volume_id"]))
        if volume["origin"] != "hub-created" or (row["backend"], row["size_gib"]) != (
            volume["backend"],
            volume["size_gib"],
        ):
            raise MigrationError("source managed volume quota does not bind the exact creation")
    for row in data.get(EFFECT_TABLE, ()):
        owned(row, volumes.get(row["volume_id"]))
        if row["instance_id"] is not None:
            owned(row, attachments.get((row["instance_id"], row["volume_id"])))


async def migrate(
    source_url: str,
    destination_url: str,
    *,
    dry_run: bool = False,
    reviewed_mapping: list[dict] | None = None,
    source_inspector_url: str | None = None,
    destination_inspector_url: str | None = None,
) -> dict[str, int]:
    """Offline copy into an initialized empty destination after backup/review."""
    source_address, destination_address = make_url(source_url), make_url(destination_url)
    if source_address == destination_address:
        raise MigrationError("source and destination databases must differ")
    mapping = reviewed_mapping if reviewed_mapping is not None else []
    if not isinstance(mapping, list) or any(
        not isinstance(entry, dict)
        or set(entry) != {"table", "key", "values"}
        or not isinstance(entry["table"], str)
        or not isinstance(entry["key"], dict)
        or not isinstance(entry["values"], dict)
        for entry in mapping
    ):
        raise MigrationError("reviewed mapping must be a JSON list of table/key/values records")
    used: set[int] = set()
    planned: list[tuple[Table, list[dict]]] = []

    copied: dict[str, int] = {}
    async with AsyncExitStack() as stack:
        _validate_copy_urls(source_address, source_inspector_url)
        source_engine = create_async_engine(source_url, pool_pre_ping=True)
        stack.push_async_callback(source_engine.dispose)
        source = await stack.enter_async_context(source_engine.connect())
        await _require_no_native_state(source, source_inspector_url)

        _validate_copy_urls(destination_address, destination_inspector_url)
        destination_engine = create_async_engine(destination_url, pool_pre_ping=True)
        stack.push_async_callback(destination_engine.dispose)
        async with destination_engine.begin() as destination:
            await _require_no_native_state(destination, destination_inspector_url, destination=True)
            source_names = set(await source.run_sync(lambda connection: inspect(connection).get_table_names()))
            present_volumes = source_names.intersection(VOLUME_TABLES)
            if present_volumes and present_volumes != set(VOLUME_TABLES):
                raise MigrationError("source managed volume schema is incomplete")
            native_names = {name for name in _TABLES if name.startswith(("palimpsest_package_", "palimpsest_packages"))}
            present_native = source_names & native_names
            if present_native and present_native != native_names:
                raise MigrationError("source native package schema is incomplete")
            present_quota = source_names & _QUOTA_TABLES
            if present_quota and present_quota != _QUOTA_TABLES:
                raise MigrationError("source image quota schema is incomplete")
            present_migrations = source_names & MIGRATION_TABLES
            if present_migrations and present_migrations != MIGRATION_TABLES:
                raise MigrationError("source base-migration schema is incomplete")
            present_compositions = source_names & COMPOSITION_TABLES
            if present_compositions and present_compositions != COMPOSITION_TABLES:
                raise MigrationError("source composition schema is incomplete")
            if present_compositions and present_migrations != MIGRATION_TABLES:
                raise MigrationError("source composition origin schema is incomplete")
            published: dict[str, dict] = {}
            for table_name in _TABLES:
                destination_table = await _reflect(destination, table_name)
                destination_count = await _row_count(destination, destination_table)
                if destination_count:
                    raise MigrationError(f"destination table {table_name!r} is not empty")
                try:
                    source_table = await _reflect(source, table_name)
                except NoSuchTableError:
                    if table_name == ORIGIN_TABLE:
                        legacy = [
                            {"image_id": identity, "manifest_digest": row["manifest_digest"], "kind": "legacy"}
                            for identity, row in published.items()
                        ]
                        copied[table_name] = len(legacy)
                        planned.append((destination_table, legacy))
                        continue
                    if (
                        table_name
                        not in {
                            "palimpsest_hub_layer_access",
                            "palimpsest_hub_builds",
                            "palimpsest_worker_claims",
                            "palimpsest_image_export_delegations",
                            "palimpsest_hub_build_contexts",
                            "palimpsest_hub_git_links",
                            "palimpsest_hub_git_contexts",
                            "palimpsest_hub_image_jobs",
                            _JOB_SIZES,
                            "palimpsest_hub_publication_payloads",
                            "palimpsest_hub_layer_nodes",
                            "palimpsest_hub_published_images",
                            "palimpsest_hub_image_memberships",
                            "palimpsest_hub_instances",
                            "palimpsest_hub_instance_lifecycle",
                            "palimpsest_runtime_blob_references",
                            _IMAGE_KEYS,
                            _SOURCE_BLOBS,
                        }
                        and table_name not in MIGRATION_TABLES
                        and table_name not in COMPOSITION_TABLES
                        and table_name not in VOLUME_TABLES
                        and not table_name.startswith(("palimpsest_package_", "palimpsest_packages", _QUOTA_PREFIX))
                    ):
                        raise
                    copied[table_name] = 0
                    continue
                # Declarative types preserve exact identities and JSON across SQLite/MariaDB.
                if table_name in VOLUME_TABLES:
                    source_table = destination_table = Base.metadata.tables[table_name]
                rows = [dict(row) for row in (await source.execute(select(source_table))).mappings()]
                rows = _reviewed_image_rows(source_table, rows, mapping, used)
                if table_name == "palimpsest_hub_image_memberships" and not isinstance(
                    destination_table.c.reuse_projects_json.type, JSON
                ):
                    for row in rows:
                        row["reuse_projects_json"] = json.dumps(row["reuse_projects_json"])
                if table_name == "palimpsest_hub_layer_nodes":
                    rows = _ordered_layer_nodes(rows)
                if table_name == "palimpsest_hub_builds":
                    # Retired SQL-connected builder location is not HTTP attempt authority.
                    for row in rows:
                        row.pop("execution_node", None)
                if table_name in _QUOTA_TABLES:
                    _validate_quota_rows(table_name, rows, source_table)
                if table_name == "palimpsest_hub_published_images":
                    published = {row["id"]: row for row in rows}
                if table_name == ORIGIN_TABLE and {row["image_id"]: row["manifest_digest"] for row in rows} != {
                    identity: row["manifest_digest"] for identity, row in published.items()
                }:
                    raise MigrationError("source image origin classifications are incomplete or inconsistent")
                if table_name in {CHECK_TABLE, RECORD_TABLE}:
                    for row in rows:
                        for field in ("seal", "slots") if table_name == RECORD_TABLE else ("seal",):
                            if isinstance(row[field], str) and isinstance(destination_table.c[field].type, JSON):
                                row[field] = json.loads(row[field])
                            elif not isinstance(row[field], str) and not isinstance(
                                destination_table.c[field].type, JSON
                            ):
                                row[field] = json.dumps(row[field])
                if table_name == _SOURCE_BLOBS:
                    _validate_source_blob_rows(rows, published)
                if table_name == _OVERRIDES:
                    _validate_override_rows(rows)
                    for row in rows:
                        for field in ("old_limits", "new_limits"):
                            if row[field] is not None and not isinstance(destination_table.c[field].type, JSON):
                                row[field] = json.dumps(row[field])
                if table_name == _IMAGE_KEYS:
                    _validate_image_key_rows(rows)
                copied[table_name] = len(rows)
                planned.append((destination_table, rows))
            if len(used) != len(mapping):
                raise MigrationError("reviewed mapping contains unused or unknown-table records")
            _validate_volume_bindings(planned)
            for destination_table, rows in planned:
                if rows and not dry_run:
                    await destination.execute(destination_table.insert(), rows)
    return copied


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Copy Palimpsest Hub state into an initialized dedicated database")
    parser.add_argument("--source-url", required=True)
    parser.add_argument("--destination-url", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--source-native-inspector-env", default="PALIMPSEST_SOURCE_NATIVE_INSPECTOR_URL")
    parser.add_argument("--destination-native-inspector-env", default="PALIMPSEST_DESTINATION_NATIVE_INSPECTOR_URL")
    parser.add_argument(
        "--reviewed-mapping",
        type=Path,
        help="Reviewed exact-source-PK ACL mapping JSON; stop services and back up both databases first",
    )
    return parser.parse_args(argv)


def run() -> None:
    args = parse_args()
    mapping = json.loads(args.reviewed_mapping.read_text()) if args.reviewed_mapping else None
    copied = asyncio.run(
        migrate(
            args.source_url,
            args.destination_url,
            dry_run=args.dry_run,
            reviewed_mapping=mapping,
            source_inspector_url=os.environ.get(args.source_native_inspector_env),
            destination_inspector_url=os.environ.get(args.destination_native_inspector_env),
        )
    )
    mode = "would copy" if args.dry_run else "copied"
    print(f"{mode}: " + ", ".join(f"{table}={count}" for table, count in copied.items()))


if __name__ == "__main__":
    run()
