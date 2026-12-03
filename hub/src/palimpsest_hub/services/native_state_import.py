"""Read exact legacy snapshots under the standalone operation lock."""

from __future__ import annotations

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import stat
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID, uuid5

from palimpsest_local.cloud_env import HANDOFF_SCHEMA, NAME_RE, SCHEMA, WORKER_SCRATCH, CloudEnv
from palimpsest_local.native_material import (
    IDENTIFIER,
    private_bytes,
    private_directory,
    read_private_at,
    worker_public_key,
)
from palimpsest_local.nova_native_cloud import GRANT_SCHEMA, KINDS, RUN_SCHEMA, validate_probe_glibc
from palimpsest_local.nova_native_cloud import _digest as legacy_digest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from palimpsest_hub.services.native_state_connection import (
    NATIVE_DATABASE,
    NATIVE_SCHEMA_VERSION,
    NativeStateError,
    require_mariadb,
)
from palimpsest_hub.services.native_state_evidence import canonical_json, digest
from palimpsest_hub.services.native_state_recovery import legacy_recovery_projection

_MAX_LEGACY_STATE = 32 * 1024 * 1024
_HOLD_FILES = ("hub-sql-hold.json", "hub-settlement-pending.json")


def _pairs(pairs):
    value = {}
    for key, child in pairs:
        if key in value:
            raise ValueError
        value[key] = child
    return value


def _read_snapshot(parent: int) -> tuple[dict, str]:
    raw = read_private_at(parent, "state.json", maximum=_MAX_LEGACY_STATE)
    try:
        snapshot = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    except (ValueError, RecursionError):
        raise NativeStateError("invalid legacy state snapshot; HOLD") from None
    if not isinstance(snapshot, dict):
        raise NativeStateError("invalid legacy state snapshot; HOLD")
    return snapshot, "sha256:" + hashlib.sha256(raw).hexdigest()


def _reject_constant(_value: str) -> None:
    raise ValueError


def _identity(value: str) -> str:
    try:
        if str(UUID(value)) == value:
            return value
    except (ValueError, TypeError, AttributeError):
        pass
    raise NativeStateError("handoff requires canonical SQL identities")


@dataclass(frozen=True, slots=True)
class LegacySnapshot:
    directory: Path
    descriptor: int
    state: dict
    snapshot_digest: str
    hold_files: tuple[str, ...]

    def inventory(self) -> dict:
        """Return the standalone v1 recovery digests without projecting private file content."""
        native = self.state.get("native", {})
        try:
            preparation = native.get("preparation")
            history = self.state.get("history", [])
            if not isinstance(history, list) or not isinstance(native.get("runs", {}), dict):
                raise ValueError
            runs = native.get("runs", {})
            if any(not isinstance(run, dict) for run in runs.values()):
                raise ValueError
            failed = {
                name: run for name, run in runs.items() if run.get("outcome") != "success" or run.get("budget_exceeded")
            }
            if any(not isinstance(event, dict) for event in history):
                raise ValueError
            return {
                "schema": "palimpsest.native-legacy-inventory.v1",
                "snapshot_digest": self.snapshot_digest,
                "preparation_sha256": legacy_digest(preparation) if preparation is not None else None,
                "history_sha256": legacy_digest(
                    {"history": [event for event in history if event.get("role") in failed]}
                ),
                "runs": {name: legacy_digest(value) for name, value in failed.items()},
                "hold_files": list(self.hold_files),
            }
        except (ValueError, AttributeError, RecursionError):
            raise NativeStateError("legacy native journal shape is unverified; HOLD") from None

    def _publish_handoff(self, *, environment_id: str, import_id: str, reserved_snapshot_digest: str) -> None:
        """Mirror an acknowledged offline SQL reservation while the original flock is held."""
        tombstone = {
            "schema": HANDOFF_SCHEMA,
            "environment_id": _identity(environment_id),
            "import_id": _identity(import_id),
            "snapshot_digest": reserved_snapshot_digest,
        }
        current, current_digest = _read_snapshot(self.descriptor)
        if self.hold_files or _holds(self.descriptor):
            raise NativeStateError("legacy snapshot changed or is held; handoff refused")
        if current == tombstone:
            return
        if (
            current.get("schema") != SCHEMA
            or current.get("name") != self.directory.name
            or current_digest != self.snapshot_digest
            or reserved_snapshot_digest != self.snapshot_digest
        ):
            raise NativeStateError("legacy snapshot changed or is held; handoff refused")
        _write_archive(self.descriptor, "state.json", canonical_json(tombstone) + b"\n")


def _holds(directory: int) -> tuple[str, ...]:
    hits = []
    for name in _HOLD_FILES:
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            continue
        hits.append(name)
    return tuple(hits)


@contextmanager
def locked_legacy(directory: Path):
    if not NAME_RE.fullmatch(directory.name):
        raise NativeStateError("invalid legacy environment name")
    with private_directory(directory) as parent:
        lock = os.open("operation.lock", os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        try:
            info = os.fstat(lock)
            if not stat.S_ISREG(info.st_mode) or (
                info.st_uid,
                info.st_gid,
                info.st_nlink,
                stat.S_IMODE(info.st_mode),
            ) != (os.geteuid(), os.getegid(), 1, 0o600):
                raise NativeStateError("legacy operation lock identity is unsafe; HOLD")
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise NativeStateError("legacy writer has not drained; HOLD") from None
            snapshot, snapshot_digest = _read_snapshot(parent)
            if snapshot.get("schema") != HANDOFF_SCHEMA and (
                snapshot.get("schema") != SCHEMA or snapshot.get("name") != directory.name
            ):
                raise NativeStateError("legacy file does not belong to this environment; HOLD")
            yield LegacySnapshot(directory, parent, snapshot, snapshot_digest, _holds(parent))
        finally:
            os.close(lock)


_LEGACY_INSTANCE_FIELDS = (
    "id",
    "project_id",
    "created_by",
    "request_id",
    "request_digest",
    "profile",
    "profile_digest",
    "image_id",
    "manifest_digest",
    "run_id",
    "status",
    "server_id",
    "error_code",
)
_LEGACY_RESUME_FIELDS = ("project_id", "request_id", "instance_id", "request_digest", "approval_digest")
_MAX_ROWS = 10000
_STATUSES = frozenset({"creating", "retained", "resuming", "deleting", "deleted", "held", "error"})
_SHA = re.compile(r"[0-9a-f]{64}")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_GRANT = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_RUN = re.compile(r"native-[0-9a-f]{32}")
_COUNTERS = (*KINDS, "cpu_servers", "gpu_servers", "gpu_seconds")
_MATERIAL_MAX = 64 * 1024
_ENROLLMENT_KEYS = {
    "schema",
    "snapshot_digest",
    "sql_history_digest",
    "deployment_id",
    "credential_generation",
    "preparation_generation",
    "worker_fixed_address",
    "worker_port_id",
    "archive_directory",
    "grant_files",
    "worker_key_copies",
    "verified_binding_digest",
    "drain_evidence_digest",
}


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise NativeStateError(message)


def _match(pattern: re.Pattern, value) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _object(raw: bytes | str) -> dict:
    value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_reject_constant)
    _require(isinstance(value, dict), "native handoff requires an exact JSON object")
    return value


def _path(value: str) -> Path:
    if not isinstance(value, str):
        raise NativeStateError("handoff requires canonical absolute paths")
    path = Path(value)
    _require(path.is_absolute() and ".." not in path.parts and str(path) == value, "unsafe handoff path")
    return path


def _enrollment(path: Path, expected_digest: str) -> tuple[dict, str]:
    raw = private_bytes(path, maximum=_MATERIAL_MAX)
    actual = "sha256:" + hashlib.sha256(raw).hexdigest()
    _require(actual == expected_digest, "handoff enrollment differs from the reviewed bytes")
    value = _object(raw)
    _require(
        set(value) == _ENROLLMENT_KEYS
        and value["schema"] == "palimpsest.native-enrollment.v1"
        and all(
            _match(_DIGEST, value[key])
            for key in ("snapshot_digest", "sql_history_digest", "verified_binding_digest", "drain_evidence_digest")
        )
        and all(_match(IDENTIFIER, value[key]) for key in ("credential_generation", "preparation_generation")),
        "invalid reviewed native enrollment",
    )
    _identity(value["deployment_id"])
    _identity(value["worker_port_id"])
    _ipv4(value["worker_fixed_address"])
    return value, actual


def _ipv4(value) -> str:
    if not isinstance(value, str) or str(ipaddress.IPv4Address(value)) != value:
        raise NativeStateError("handoff requires an exact worker or DNS IPv4 address")
    return value


def _counter(value) -> bool:
    return type(value) is int and 0 <= value <= 2**53 - 1


def _floors(mirrors: list[dict], runs: list[tuple[str, dict]]) -> dict:
    """Reconcile cumulative snapshots with unique charge evidence, never add duplicate mirrors."""
    grants: dict[str, dict] = {}
    vectors: dict[str, set[tuple]] = {}
    charges: dict[str, dict] = {}
    for mirror in mirrors:
        _require(isinstance(mirror, dict) and len(mirror) <= _MAX_ROWS, "invalid legacy grant mirror")
        for grant_id, entry in mirror.items():
            _require(
                _match(_GRANT, grant_id)
                and isinstance(entry, dict)
                and set(entry) == {"digest", "used", "gpu_seconds"}
                and _match(_DIGEST, entry["digest"])
                and isinstance(entry["used"], dict)
                and set(entry["used"]) == set(_COUNTERS[:-1]),
                "unknown legacy grant attribution",
            )
            counters = {**entry["used"], "gpu_seconds": entry["gpu_seconds"]}
            _require(all(map(_counter, counters.values())), "invalid legacy grant counter")
            grant = grants.setdefault(grant_id, {"digest": entry["digest"], "floor": dict.fromkeys(_COUNTERS, 0)})
            _require(grant["digest"] == entry["digest"], "legacy grant identity collision")
            vectors.setdefault(grant_id, set()).add(tuple(counters[key] for key in _COUNTERS))
    for grant_id, observed in vectors.items():
        ordered = sorted(observed)
        _require(
            all(
                all(a <= b for a, b in zip(left, right, strict=True))
                for left, right in zip(ordered, ordered[1:], strict=False)
            ),
            "incomparable legacy grant histories; HOLD",
        )
        grants[grant_id]["floor"] = dict(zip(_COUNTERS, ordered[-1], strict=True))
    for run_id, run in runs:
        _require(
            isinstance(run, dict)
            and _match(_RUN, run_id)
            and run.get("run_id") == run_id
            and run.get("schema") == RUN_SCHEMA
            and run.get("status") == "cleaned"
            and not any(run.get(key) for key in ("enrolled", "enrollment_intent", "cleanup_errors"))
            and _reaped(run)
            and (
                run.get("last_resume") is None
                or (isinstance(run["last_resume"], dict) and run["last_resume"].get("status") == "confirmed")
            )
            and _match(_GRANT, run.get("grant_id"))
            and run["grant_id"] in grants
            and run.get("phase") in ("cpu", "gpu")
            and _counter(run.get("allocation_seconds"))
            and 1 <= run["allocation_seconds"] <= 3600
            and _counter(run.get("boot_gib"))
            and 4 <= run["boot_gib"] <= 80,
            "nonterminal or unattributed legacy run; HOLD",
        )
        charge = {key: run[key] for key in ("grant_id", "phase", "allocation_seconds", "boot_gib")}
        charge["intent_digest"] = legacy_digest(
            {
                key: run.get(key)
                for key in (
                    "source_digest",
                    "source_project_id",
                    "package_sha256",
                    "nonce",
                    "server_id",
                    "flavor_id",
                    "command",
                    "keep",
                )
            }
        )
        _require(charges.setdefault(run_id, charge) == charge, "divergent legacy run charge; HOLD")
    totals: dict[str, dict] = {}
    attributed: dict[str, dict] = {}
    for run_id, charge in charges.items():
        grant_id = charge["grant_id"]
        attributed.setdefault(grant_id, {})[run_id] = charge
        totals_for_grant = totals.setdefault(grant_id, dict.fromkeys(_COUNTERS, 0))
        for key in (*KINDS, charge["phase"] + "_servers"):
            totals_for_grant[key] += 1
        if charge["phase"] == "gpu":
            totals_for_grant["gpu_seconds"] += charge["allocation_seconds"]
    for grant_id, grant in grants.items():
        known = totals.get(grant_id)
        grant["floor"] = {
            key: max(value, known[key] if known is not None else 0) for key, value in grant["floor"].items()
        }
        grant["charges"] = attributed.get(grant_id, {})
    return grants


def _reaped(record: dict) -> bool:
    hold = record.get("certificate_hold")
    return hold is None or isinstance(hold, dict) and hold.get("status") == "reaped"


async def _read_sql_history(connection: AsyncConnection, general_database: str) -> tuple[list[dict], list[dict]]:
    await require_mariadb(connection)
    if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", general_database) or general_database == NATIVE_DATABASE:
        raise NativeStateError("historical import requires the exact distinct ordinary Hub database")
    schema = f"`{general_database}`"
    results = []
    for fields, suffix, order in (
        (_LEGACY_INSTANCE_FIELDS, "instances", "id"),
        (_LEGACY_RESUME_FIELDS, "resume_requests", "project_id, request_id"),
    ):
        projection = ", ".join(fields) + ", TIMESTAMPDIFF(MICROSECOND, '1970-01-01', created_at) AS created_us"
        if suffix == "instances":
            projection += (
                ", TIMESTAMPDIFF(MICROSECOND, '1970-01-01', updated_at) AS updated_us, "
                "SHA2(journal_json, 256) AS legacy_journal_sha256, "
                "JSON_VALUE(spec_json, '$.request.name') AS display_name, "
                "JSON_EXTRACT(spec_json, '$.request.keep') = 'true' AS retain_requested"
            )
        rows = (
            (
                await connection.execute(
                    text(f"SELECT {projection} FROM {schema}.palimpsest_native_{suffix} ORDER BY {order} LIMIT :bound"),
                    {"bound": _MAX_ROWS + 1},
                )
            )
            .mappings()
            .all()
        )
        if len(rows) > _MAX_ROWS:
            raise NativeStateError("historical native SQL inventory exceeds the offline transaction bound")
        results.append([dict(row) for row in rows])
    return results[0], results[1]


def _history_evidence(instances: list[dict], resumes: list[dict]) -> dict:
    ids = {row["id"]: row for row in instances}
    creates = {(row["project_id"], row["request_id"]) for row in instances}
    for row in instances:
        _identity(row["id"])
        _identity(row["image_id"])
        _identity(row["request_id"])
        if row["server_id"] is not None:
            _identity(row["server_id"])
        if (
            not isinstance(row["display_name"], str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", row["display_name"])
            or row["retain_requested"] not in (0, 1)
            or row["status"] not in _STATUSES
            or any(not re.fullmatch(r"[0-9a-f]{32}", row[key]) for key in ("project_id", "created_by"))
            or any(
                not re.fullmatch(r"sha256:[0-9a-f]{64}", row[key])
                for key in ("request_digest", "manifest_digest", "profile_digest")
            )
            or row["created_us"] < 0
            or row["updated_us"] < row["created_us"]
        ):
            raise NativeStateError("legacy SQL native identity or projection is not verified")
    for row in resumes:
        owner = ids.get(row["instance_id"])
        _identity(row["request_id"])
        if (
            owner is None
            or owner["project_id"] != row["project_id"]
            or (row["project_id"], row["request_id"]) in creates
            or any(not re.fullmatch(r"sha256:[0-9a-f]{64}", row[key]) for key in ("request_digest", "approval_digest"))
            or row["created_us"] < 0
        ):
            raise NativeStateError("legacy SQL resume request binding is not verified")
    return {
        "version": "legacy-native-sql-history-v1",
        "history_sha256": digest({"instances": instances, "resumes": resumes}),
        "instance_count": len(instances),
        "resume_count": len(resumes),
        "nonterminal_count": sum(row["status"] != "deleted" for row in instances),
    }


async def sql_history_inventory(connection: AsyncConnection, general_database: str) -> dict:
    return _history_evidence(*await _read_sql_history(connection, general_database))


async def import_sql_history(
    connection: AsyncConnection, general_database: str, *, import_id: str, expected_digest: str
) -> dict:
    """Reserve reviewed legacy SQL identities. Their journal bytes remain historical."""
    await require_mariadb(connection)
    import_id = _identity(import_id)
    if await connection.scalar(text("SELECT DATABASE()")) != NATIVE_DATABASE:
        raise NativeStateError("historical SQL import requires the dedicated native database")
    marker = (
        await connection.execute(
            text(
                "SELECT installation_id, custody_mode FROM palimpsest_native_state_schema "
                "WHERE singleton=1 AND schema_version=:version AND writer_protocol=:version FOR UPDATE"
            ),
            {"version": NATIVE_SCHEMA_VERSION},
        )
    ).one_or_none()
    if marker is None or marker.custody_mode not in {"offline", "importing"}:
        raise NativeStateError("historical SQL import is allowed only with native authority disabled")
    instances, resumes = await _read_sql_history(connection, general_database)
    evidence = _history_evidence(instances, resumes)
    if evidence["history_sha256"] != expected_digest:
        raise NativeStateError("legacy SQL native history differs from the reviewed snapshot")
    prior = (
        await connection.execute(
            text(
                "SELECT receipt_id, evidence_json FROM palimpsest_native_admin_receipts "
                "WHERE action='import-sql-history' AND installation_id=:installation LIMIT 1"
            ),
            {"installation": marker.installation_id},
        )
    ).one_or_none()
    if prior is not None:
        if prior.receipt_id == import_id and json.loads(prior.evidence_json) == evidence:
            return evidence
        raise NativeStateError("historical SQL import already bound to another receipt or snapshot")
    if instances:
        fields = ", ".join((*_LEGACY_INSTANCE_FIELDS, "display_name", "retain_requested"))
        parameters = ", ".join(f":{field}" for field in (*_LEGACY_INSTANCE_FIELDS, "display_name", "retain_requested"))
        await connection.execute(
            text(
                f"INSERT INTO palimpsest_native_instances ({fields}, historical, created_at, updated_at) "
                f"VALUES ({parameters}, TRUE, TIMESTAMPADD(MICROSECOND, :created_us, '1970-01-01'), "
                "TIMESTAMPADD(MICROSECOND, :updated_us, '1970-01-01'))"
            ),
            instances,
        )
    if resumes:
        fields = ", ".join(_LEGACY_RESUME_FIELDS)
        parameters = ", ".join(f":{field}" for field in _LEGACY_RESUME_FIELDS)
        await connection.execute(
            text(
                f"INSERT INTO palimpsest_native_resume_requests ({fields}, created_at) "
                f"VALUES ({parameters}, TIMESTAMPADD(MICROSECOND, :created_us, '1970-01-01'))"
            ),
            resumes,
        )
    await connection.execute(
        text(
            "UPDATE palimpsest_native_state_schema SET custody_mode='importing', revision=revision+1 WHERE singleton=1"
        )
    )
    await connection.execute(
        text(
            "INSERT INTO palimpsest_native_admin_receipts "
            "(receipt_id, installation_id, actor, action, receipt_digest, evidence_json, created_us) "
            "VALUES (:id, :installation, SUBSTRING_INDEX(USER(), '@', 1), 'import-sql-history', :digest, :evidence, "
            "CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED))"
        ),
        {
            "id": import_id,
            "installation": marker.installation_id,
            "digest": digest({"installation": marker.installation_id, "id": import_id, "evidence": evidence}),
            "evidence": canonical_json(evidence).decode(),
        },
    )
    await connection.commit()
    return evidence


def _preparation(snapshot: LegacySnapshot, state: dict, enrollment: dict) -> tuple[dict, dict]:
    marker = state.get("marker")
    project, user = state.get("project_id"), state.get("user_id")
    _require(
        all(_match(re.compile(r"[0-9a-f]{32}"), value) for value in (marker, project, user))
        and state.get("worker_ready") is True,
        "unverified original native owner or worker",
    )
    native = state["native"]
    resources = state["resources"]
    prepared = native["preparation"]
    config = prepared["config"]
    _require(
        prepared.get("status") == "prepared"
        and prepared.get("service_started") is True
        and prepared.get("service_start_intent") is True
        and config.get("start_service") is True
        and not native.get("transport_holds")
        and _reaped(prepared)
        and "ca_key_file" not in prepared
        and all(isinstance(bucket, dict) for bucket in resources.values())
        and not any(bucket for kind, bucket in resources.items() if kind.startswith("native_"))
        and not any(_match(_RUN, role) for bucket in resources.values() for role in bucket)
        and not any(record.get("status") != "confirmed" for bucket in resources.values() for record in bucket.values()),
        "legacy preparation or effects are not terminal and verified; HOLD",
    )

    def resource(kind, role):
        record = resources[kind][role]
        _require(record.get("project_id") == project, "legacy resource project binding differs")
        return record

    worker = resource("servers", "worker")
    share = resource("shares", "layers")
    worker_access = resource("access_rules", "worker")
    fip = resource("floating_ips", "worker")
    keypair = resource("keypairs", "env")
    network_id = _identity(state["network_id"])
    group = resources["security_groups"]["env"]
    group_id = _identity(group["id"])
    _require(
        group.get("project_id") == project
        or (
            group.get("owned") is False
            and group.get("project_id") is None
            and state["settings"].get("security_group") == group_id
        ),
        "legacy security group project or reviewed pre-existing ID differs",
    )
    worker_id, share_id = _identity(worker["id"]), _identity(share["id"])
    _require(
        worker_access["share_id"] == share_id
        and worker_access["level"] == "rw"
        and worker_access["access_to"] == f"pal-{marker[:12]}-worker",
        "legacy worker Ceph access rule differs from the original share binding",
    )
    worker_access_id = _identity(worker_access["id"])
    export = share["export"]
    _require(isinstance(export, str) and 0 < len(export) <= 1024, "legacy share export is unverified")
    CloudEnv._validate_export(export)
    address = _ipv4(worker["address"])
    _require(
        fip["server_id"] == worker_id
        and fip["port_id"] == enrollment["worker_port_id"]
        and fip["address"] == address
        and keypair["user_id"] == user
        and keypair["id"] == keypair["name"]
        and _match(re.compile(r"[A-Za-z0-9_.-]{1,128}"), keypair["id"])
        and _match(re.compile(r"ssh-ed25519 [A-Za-z0-9+/=]+(?: [\x21-\x7e ]+)?"), keypair["public_key"]),
        "legacy worker binding differs from the verified enrollment",
    )
    _identity(fip["id"])
    host_keys = read_private_at(snapshot.descriptor, "known_hosts", maximum=_MATERIAL_MAX).decode("ascii").splitlines()
    pins = sorted({line for line in host_keys if line.startswith(address + " ")})
    _require(
        bool(pins)
        and len(pins) <= 8
        and all(
            _match(
                re.compile(r"(?:ssh-ed25519|ssh-rsa|ecdsa-sha2-nistp(?:256|384|521)) [A-Za-z0-9+/=]{16,8192}"),
                line[len(address) + 1 :],
            )
            for line in pins
        ),
        "exact worker host pins are required",
    )
    hash_fields = ("package_sha256", "runtime_sha256", "probe_sha256", "probe_source_sha256")
    probe_glibc = prepared.get("probe_glibc_max")
    _require(
        _match(re.compile(r"[0-9]{1,3}\.[0-9]{1,3}(?:\.[0-9]{1,3})?"), probe_glibc)
        and validate_probe_glibc(f"GLIBC_{probe_glibc}".encode("ascii")) == probe_glibc,
        "legacy probe GLIBC evidence is missing or incompatible",
    )
    tls = prepared["worker_tls_fingerprints"]
    dns = config["dns"]
    _require(
        all(_match(_SHA, prepared.get(key)) for key in hash_fields)
        and state["worker_package_sha256"] == prepared["package_sha256"]
        and isinstance(tls, dict)
        and set(tls) == {"ca.pem", "server.pem"}
        and all(_match(_SHA, value) for value in tls.values())
        and isinstance(dns, list)
        and 1 <= len(dns) <= 8
        and (prepared["source_digest"] is None or _match(_DIGEST, prepared["source_digest"])),
        "legacy artifact or worker TLS binding is not verified",
    )
    remote = prepared["remote"]
    base = f"{WORKER_SCRATCH}/native-{marker}"
    package = prepared["package_sha256"]
    _require(
        remote in (base, f"{base}/generation-{package}")
        and prepared["service_unit"]
        in (f"palimpsest-native-{marker}.service", f"palimpsest-native-{marker}-{package[:16]}.service")
        and config["runtime_script_path"] == remote + "/nova_ceph_boot.py"
        and prepared["probe_path"] == remote + "/cuda-probe",
        "legacy service paths differ from the environment binding",
    )
    _path(config["bundle_path"])
    environment = {
        "marker": marker,
        "deployment_id": enrollment["deployment_id"],
        "project_id": project,
        "user_id": user,
        "worker_id": worker_id,
        "share_id": share_id,
        "export_path": export,
        "legacy_path_digest": legacy_digest(
            {"root": str(snapshot.directory.parent), "environment": snapshot.directory.name}
        ),
        "preparation_generation": enrollment["preparation_generation"],
    }
    evidence = {
        "version": "native-preparation-v1",
        "cloud_environment": snapshot.directory.name,
        "source_package_sha256": package,
        "worker_address": address,
        "worker_fixed_address": enrollment["worker_fixed_address"],
        "worker_host_keys": pins,
        "worker_port_id": enrollment["worker_port_id"],
        "worker_floating_ip_id": fip["id"],
        "worker_access_rule": {"id": worker_access_id, "access_to": worker_access["access_to"], "level": "rw"},
        "network_id": network_id,
        "security_group_id": group_id,
        "worker_keypair": {"id": keypair["id"], "public_key": " ".join(keypair["public_key"].split()[:2])},
        "worker_tls_fingerprints": tls,
        "dns": [_ipv4(value) for value in dns],
        "verified_binding_digest": enrollment["verified_binding_digest"],
        "drain_evidence_digest": enrollment["drain_evidence_digest"],
        "service_started": prepared["service_started"],
        "service_start_intent": prepared["service_start_intent"],
        "service_terminal_status": prepared["status"],
        "bundle_path": config["bundle_path"],
        "runtime_script_path": config["runtime_script_path"],
        **{
            key: prepared[key]
            for key in (*hash_fields, "probe_glibc_max", "source_digest", "remote", "service_unit", "probe_path")
        },
    }
    return environment, evidence


def _read_optional(directory: int, name: str, *, maximum: int = _MATERIAL_MAX) -> bytes | None:
    try:
        return read_private_at(directory, name, maximum=maximum)
    except FileNotFoundError:
        return None


def _retire_paths(directory: Path, enrollment_path: Path, enrollment: dict, archive: Path) -> list:
    grants, keys = enrollment["grant_files"], enrollment["worker_key_copies"]
    _require(
        isinstance(grants, list) and isinstance(keys, list) and len(grants) + len(keys) <= 256,
        "invalid legacy credential census",
    )
    paths = [(f"grant-{index}.json", _path(value)) for index, value in enumerate(grants)]
    paths += [("worker.key", directory / "id_ed25519")]
    paths += [(f"worker-{index}.key", _path(value)) for index, value in enumerate(keys)]
    _require(
        archive != directory
        and not archive.is_relative_to(directory)
        and not directory.is_relative_to(archive)
        and len({path for _, path in paths}) == len(paths)
        and not any(
            path
            in {
                directory,
                enrollment_path,
                directory / "state.json",
                directory / "state.json.pending",
                directory / "operation.lock",
                directory / "known_hosts",
                *(directory / hold for hold in _HOLD_FILES),
            }
            or path.is_relative_to(archive)
            for _, path in paths
        ),
        "native handoff archive and runnable inputs must not overlap",
    )
    return paths


def _check_top_level(snapshot: LegacySnapshot, state: dict, paths: list, *, allow_pending: bool) -> bool:
    root = snapshot.directory
    expected = {"state.json", "operation.lock", "known_hosts", "id_ed25519.pub", "native"}
    expected.update(path.relative_to(root).parts[0] for _, path in paths if path.is_relative_to(root))
    for rule in state["resources"].get("access_rules", {}).values():
        if _match(_GRANT, rule.get("access_to")):
            expected.add(f"cephx-{rule['access_to']}.key")
    pending = "state.json.pending"
    if allow_pending:
        expected.add(pending)
    names = set(os.listdir(snapshot.descriptor))
    _require(names <= expected, "standalone environment contains unreviewed local files; HOLD")
    for name in names:
        info = os.stat(name, dir_fd=snapshot.descriptor, follow_symlinks=False)
        _require(
            (info.st_uid, info.st_gid) == (os.geteuid(), os.getegid())
            and not info.st_mode & 0o022
            and (
                (stat.S_ISDIR(info.st_mode) and name == "native" and stat.S_IMODE(info.st_mode) == 0o700)
                or (stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            ),
            "standalone environment contains an unsafe local entry; HOLD",
        )
    return pending in names


def _material(snapshot: LegacySnapshot, archive: int, paths: list, *, allow_archived: bool, retired: bool) -> dict:
    documents = {}
    for leaf, path in paths:
        if path.parent == snapshot.directory:
            live = _read_optional(snapshot.descriptor, path.name)
        else:
            with private_directory(path.parent) as source:
                live = _read_optional(source, path.name)
        saved = _read_optional(archive, leaf)
        _require(
            (saved is None or allow_archived)
            and (not retired or live is None)
            and (live is not None or saved is not None)
            and (live is None or saved is None or live == saved),
            "legacy credential custody changed or could not be proven",
        )
        documents[leaf] = live if live is not None else saved
    return documents


def _historical_approvals(material: dict, environment: dict, evidence: dict, floors: dict, prepared: dict) -> dict:
    approvals = {}
    for leaf, data in material.items():
        if not leaf.startswith("grant-"):
            _require(
                worker_public_key(data).decode("ascii").strip() == evidence["worker_keypair"]["public_key"],
                "legacy private worker key differs from the original provider keypair",
            )
            continue
        value = _object(data)
        grant_id = value.get("grant_id")
        expiry, cleanup = value.get("expires_unix"), value.get("cleanup_expires_unix")
        _require(
            value.get("schema") == GRANT_SCHEMA
            and _match(_GRANT, grant_id)
            and grant_id in floors
            and value.get("project_id") == environment["project_id"]
            and value.get("environment") == evidence["cloud_environment"]
            and _counter(expiry)
            and _counter(cleanup)
            and 0 < expiry < cleanup <= expiry + 3600
            and cleanup < 2**64 // 1_000_000
            and floors[grant_id]["digest"] == legacy_digest(value),
            "legacy grant file differs from its original immutable scope or ledger",
        )
        approvals[grant_id] = (expiry * 1_000_000, cleanup * 1_000_000)
        if grant_id == prepared.get("grant_id"):
            _require(
                isinstance(value.get("actions"), list)
                and "prepare" in value["actions"]
                and value.get("source_package_sha256") == evidence["package_sha256"]
                and value.get("probe_source_sha256") == evidence["probe_source_sha256"]
                and value.get("source_digest") == evidence["source_digest"],
                "legacy preparation approval does not bind the exact worker artifacts",
            )
    _require(
        approvals.keys() == floors.keys() and prepared.get("grant_id") in approvals,
        "legacy credential census does not cover every recorded grant",
    )
    return approvals


def _write_archive(archive: int, leaf: str, data: bytes) -> None:
    """Use one receipt-bound stage name so an interrupted archive write can be replayed."""
    pending = leaf + ".pending"
    descriptor = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=archive)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(pending, leaf, src_dir_fd=archive, dst_dir_fd=archive)
    os.fsync(archive)


def _clear_archive_pending(archive: int, names: set[str]) -> None:
    for name in sorted(names):
        info = os.stat(name, dir_fd=archive, follow_symlinks=False)
        _require(
            stat.S_ISREG(info.st_mode)
            and (info.st_uid, info.st_gid, info.st_nlink, stat.S_IMODE(info.st_mode))
            == (os.geteuid(), os.getegid(), 1, 0o600),
            "unexpected object in the handoff archive",
        )
        os.unlink(name, dir_fd=archive)
    os.fsync(archive)


def _archive_input(snapshot: LegacySnapshot, archive: int, source: int, name: str, leaf: str, expected: bytes) -> None:
    saved = _read_optional(archive, leaf)
    live = _read_optional(source, name)
    _require(
        (saved is None or saved == expected)
        and (live is None or live == expected)
        and (saved is not None or live is not None),
        "legacy credential changed after SQL reservation",
    )
    if saved is None:
        _write_archive(archive, leaf, expected)
    # Replay may observe the archive publication or unlink before their directory fsyncs.
    os.fsync(archive)
    if live is not None:
        _require(not _holds(snapshot.descriptor), "legacy HOLD appeared during credential retirement")
        os.unlink(name, dir_fd=source)
    os.fsync(source)


async def _handoff_marker(connection: AsyncConnection) -> str:
    mutex = await connection.scalar(
        text("SELECT name FROM palimpsest_native_admission_mutex WHERE name='build-api:native-admission' FOR UPDATE")
    )
    marker = (
        await connection.execute(
            text(
                "SELECT installation_id, custody_mode FROM palimpsest_native_state_schema "
                "WHERE singleton=1 AND schema_version=:version AND writer_protocol=:version FOR UPDATE"
            ),
            {"version": NATIVE_SCHEMA_VERSION},
        )
    ).one_or_none()
    _require(
        mutex == "build-api:native-admission"
        and marker is not None
        and marker.custody_mode in {"offline", "importing"},
        "handoff requires a disabled and compatible SQL installation",
    )
    return marker.installation_id


async def _receipt(connection: AsyncConnection, receipt_id: str):
    return (
        await connection.execute(
            text(
                "SELECT installation_id, environment_id, action, receipt_digest, evidence_json "
                "FROM palimpsest_native_admin_receipts WHERE receipt_id=:id"
            ),
            {"id": receipt_id},
        )
    ).one_or_none()


def _receipt_digest(installation: str, receipt_id: str, action: str, evidence: dict) -> str:
    return digest({"installation": installation, "receipt_id": receipt_id, "action": action, "evidence": evidence})


def _match_receipt(receipt, installation: str, receipt_id: str, action: str, evidence: dict) -> None:
    _require(
        receipt is not None
        and receipt.installation_id == installation
        and receipt.environment_id == evidence["environment_id"]
        and receipt.action == action
        and receipt.receipt_digest == _receipt_digest(installation, receipt_id, action, evidence)
        and _object(receipt.evidence_json) == evidence,
        "native handoff receipt conflicts with the exact requested enrollment",
    )


async def _insert_receipt(
    connection: AsyncConnection, installation: str, receipt_id: str, action: str, evidence: dict
) -> None:
    await connection.execute(
        text(
            "INSERT INTO palimpsest_native_admin_receipts "
            "(receipt_id, installation_id, environment_id, actor, action, receipt_digest, evidence_json, created_us) "
            "VALUES (:id, :installation, :environment, SUBSTRING_INDEX(USER(), '@', 1), :action, :digest, :evidence, "
            "CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED))"
        ),
        {
            "id": receipt_id,
            "installation": installation,
            "environment": evidence["environment_id"],
            "action": action,
            "digest": _receipt_digest(installation, receipt_id, action, evidence),
            "evidence": canonical_json(evidence).decode(),
        },
    )


async def _historical_sources(
    connection: AsyncConnection,
    general_database: str,
    installation: str,
    environment: dict,
    expected_history: str,
    state: dict,
) -> tuple[list[dict], list[tuple[str, dict]], str]:
    instances, resumes = await _read_sql_history(connection, general_database)
    history = _history_evidence(instances, resumes)
    imported = (
        await connection.execute(
            text(
                "SELECT evidence_json FROM palimpsest_native_admin_receipts "
                "WHERE action='import-sql-history' AND installation_id=:installation LIMIT 1"
            ),
            {"installation": installation},
        )
    ).one_or_none()
    _require(
        imported is not None
        and _object(imported.evidence_json) == history
        and expected_history == history["history_sha256"]
        and history["nonterminal_count"] == 0,
        "reviewed SQL history is not reserved and drained; HOLD",
    )
    native = state["native"]
    _require(isinstance(native["runs"], dict) and len(native["runs"]) <= _MAX_ROWS, "invalid standalone run inventory")
    runs = list(native["runs"].items())
    mirrors = [native["grants"]]
    scope_rows = (
        (
            await connection.execute(
                text(
                    f"SELECT id, environment_digest, OCTET_LENGTH(journal_json) "
                    f"FROM `{general_database}`.palimpsest_native_instances ORDER BY id LIMIT :bound"
                ),
                {"bound": _MAX_ROWS + 1},
            )
        )
        .tuples()
        .all()
    )
    bindings = {row_id: (scope, size) for row_id, scope, size in scope_rows}
    _require(
        set(bindings) == {row["id"] for row in instances}
        and all(_match(_DIGEST, scope) for scope, _ in bindings.values()),
        "historical SQL environment attribution is unknown; HOLD",
    )
    scoped_bytes = 0
    scoped = {}
    for row in instances:
        scope, size = bindings[row["id"]]
        if scope != environment["legacy_path_digest"]:
            _require(row["run_id"] not in native["runs"], "legacy SQL run is attributed to another environment; HOLD")
            continue
        _require(
            row["project_id"] == environment["project_id"] and row["created_by"] == environment["user_id"],
            "legacy SQL run is attributed to another actor; HOLD",
        )
        scoped[row["id"]] = row
        scoped_bytes += size or 0
        _require(
            scoped_bytes <= _MAX_LEGACY_STATE and (size is None) == (row["legacy_journal_sha256"] is None),
            "legacy SQL journals exceed the import limit or changed; HOLD",
        )
        _require(size is not None or row["server_id"] is None, "legacy server lacks SQL journal evidence; HOLD")
    scope_digest = digest(sorted(scoped))
    with_journal = {key for key, row in scoped.items() if row["legacy_journal_sha256"] is not None}
    if not with_journal:
        return mirrors, runs, scope_digest
    # Inspect only the historical journal input for this exact legacy scope. Never return or persist raw bytes.
    rows = (
        (
            await connection.execute(
                text(
                    f"SELECT id, journal_json FROM `{general_database}`.palimpsest_native_instances "
                    "WHERE environment_digest=:scope AND journal_json IS NOT NULL ORDER BY id LIMIT :bound"
                ),
                {"scope": environment["legacy_path_digest"], "bound": _MAX_ROWS + 1},
            )
        )
        .tuples()
        .all()
    )
    _require({row[0] for row in rows} == with_journal, "legacy SQL journal inventory changed; HOLD")
    total_bytes = 0
    for row_id, raw in rows:
        row = scoped[row_id]
        encoded = raw.encode()
        total_bytes += len(encoded)
        _require(
            total_bytes <= _MAX_LEGACY_STATE and hashlib.sha256(encoded).hexdigest() == row["legacy_journal_sha256"],
            "legacy SQL journal exceeds the import limit or changed; HOLD",
        )
        if raw == "null":
            _require(row["server_id"] is None, "legacy server lacks SQL journal evidence; HOLD")
            continue
        journal = _object(raw)
        _require(
            set(journal) <= {"run", "grant", "resources"} and journal.get("resources", {}) == {},
            "legacy SQL journal has unknown or unresolved resource evidence; HOLD",
        )
        mirrors.append(journal.get("grant", {}))
        if journal.get("run") is not None:
            run = journal["run"]
            _require(
                isinstance(run, dict)
                and run.get("server_id") == row["server_id"]
                and run.get("source_digest") == row["manifest_digest"],
                "legacy SQL run differs from the original instance binding; HOLD",
            )
            runs.append((row["run_id"], run))
        elif row["server_id"] is not None:
            raise NativeStateError("legacy SQL server has no exact run evidence; HOLD")
    return mirrors, runs, scope_digest


async def _reserve_environment(
    connection: AsyncConnection,
    environment: dict,
    preparation: dict,
    enrollment: dict,
    floors: dict,
    approvals: dict,
    installation: str,
    import_id: str,
    evidence: dict,
) -> None:
    existing = await connection.scalar(
        text("SELECT environment_id FROM palimpsest_native_environments WHERE legacy_path_digest=:path LIMIT 1"),
        {"path": environment["legacy_path_digest"]},
    )
    _require(existing is None, "legacy environment path already has a SQL custodian")
    await connection.execute(
        text(
            "INSERT INTO palimpsest_native_environments "
            "(environment_id, marker, deployment_id, project_id, user_id, worker_id, share_id, export_path, "
            "legacy_path_digest, preparation_generation, state) "
            "VALUES (:environment_id, :marker, :deployment_id, :project_id, :user_id, :worker_id, :share_id, "
            ":export_path, :legacy_path_digest, :preparation_generation, 'disabled')"
        ),
        environment,
    )
    await connection.execute(
        text(
            "INSERT INTO palimpsest_native_preparations "
            "(environment_id, generation, credential_generation, preparation_digest, evidence_json, created_us) "
            "VALUES (:environment, :generation, :credentials, :digest, :evidence, "
            "CAST(UNIX_TIMESTAMP(CURRENT_TIMESTAMP(6))*1000000 AS UNSIGNED))"
        ),
        {
            "environment": environment["environment_id"],
            "generation": environment["preparation_generation"],
            "credentials": enrollment["credential_generation"],
            "digest": evidence["preparation_digest"],
            "evidence": canonical_json(preparation).decode(),
        },
    )
    for grant_id, entry in sorted(floors.items()):
        expiry, cleanup = approvals[grant_id]
        data = {"environment": environment["environment_id"], "grant": grant_id, "digest": entry["digest"]}
        await connection.execute(
            text(
                "INSERT INTO palimpsest_native_grants "
                "(environment_id, grant_id, digest, approval_json, expires_us, cleanup_expires_us) "
                "VALUES (:environment, :grant, :digest, :evidence, :expires, :cleanup)"
            ),
            data
            | {
                "expires": expiry,
                "cleanup": cleanup,
                "evidence": canonical_json(
                    {
                        "schema": "palimpsest.native-historical-grant.v1",
                        "grant_id": grant_id,
                        "approval_digest": entry["digest"],
                    }
                ).decode(),
            },
        )
        await connection.execute(
            text(
                "INSERT INTO palimpsest_native_grant_usage (environment_id, grant_id, state, usage_json) "
                "VALUES (:environment, :grant, 'historical', :usage)"
            ),
            data | {"usage": canonical_json(entry["floor"] | {"historical_charges": entry["charges"]}).decode()},
        )
    await _finish_receipt(connection, installation, import_id, "reserve-handoff", evidence)


async def _finish_receipt(
    connection: AsyncConnection, installation: str, receipt_id: str, action: str, evidence: dict
) -> None:
    await connection.execute(
        text("UPDATE palimpsest_native_admission_mutex SET revision=revision+1 WHERE name='build-api:native-admission'")
    )
    await connection.execute(
        text(
            "UPDATE palimpsest_native_state_schema SET custody_mode='importing', revision=revision+1 WHERE singleton=1"
        )
    )
    await _insert_receipt(connection, installation, receipt_id, action, evidence)
    await connection.commit()


async def import_enrollment(
    connection: AsyncConnection,
    general_database: str,
    *,
    directory: Path,
    enrollment_path: Path,
    expected_digest: str,
    environment_id: str,
    import_id: str,
) -> dict:
    """Reserve non-runnable SQL authority, publish a tombstone, and attest retired custody."""
    await require_mariadb(connection)
    _require(await connection.scalar(text("SELECT DATABASE()")) == NATIVE_DATABASE, "native SQL database required")
    environment_id, import_id = _identity(environment_id), _identity(import_id)
    completion_id = str(uuid5(UUID(import_id), "palimpsest.native-handoff-completion.v1"))
    directory = _path(str(directory))
    enrollment, enrollment_digest = _enrollment(enrollment_path, expected_digest)
    archive_path = _path(enrollment["archive_directory"])
    paths = _retire_paths(directory, enrollment_path, enrollment, archive_path)
    allowed_archive = {"legacy-state.json", *(leaf for leaf, _ in paths)}
    with locked_legacy(directory) as snapshot, private_directory(archive_path) as archive:
        try:
            fcntl.flock(archive, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise NativeStateError("legacy archive belongs to another in-flight handoff") from None
        _require(not snapshot.hold_files, "legacy HOLD prevents handoff")
        installation = await _handoff_marker(connection)
        reserved = await _receipt(connection, import_id)
        completed = await _receipt(connection, completion_id)
        archived_names = set(os.listdir(archive))
        pending = {leaf + ".pending" for leaf in allowed_archive} if reserved and not completed else set()
        _require(
            archived_names <= (allowed_archive | pending if reserved else set()),
            "handoff archive contains unexpected files",
        )
        expected_snapshot = enrollment["snapshot_digest"]
        tombstone = {
            "schema": HANDOFF_SCHEMA,
            "environment_id": environment_id,
            "import_id": import_id,
            "snapshot_digest": expected_snapshot,
        }
        handed_off = snapshot.state.get("schema") == HANDOFF_SCHEMA
        saved = _read_optional(archive, "legacy-state.json", maximum=_MAX_LEGACY_STATE)
        if handed_off:
            _require(
                reserved is not None and snapshot.state == tombstone and saved is not None,
                "legacy tombstone lacks the exact SQL reservation and sealed input",
            )
            raw = saved
        else:
            _require(
                completed is None and snapshot.snapshot_digest == expected_snapshot,
                "legacy snapshot differs from the reviewed enrollment",
            )
            raw = read_private_at(snapshot.descriptor, "state.json", maximum=_MAX_LEGACY_STATE)
            _require(saved is None or saved == raw, "sealed snapshot conflicts with the original legacy state")
        _require(
            "sha256:" + hashlib.sha256(raw).hexdigest() == expected_snapshot,
            "legacy input differs from its reviewed bytes",
        )
        state = _object(raw)
        _require(
            state.get("schema") == SCHEMA and state.get("name") == directory.name, "legacy snapshot identity differs"
        )
        try:
            environment, preparation = _preparation(snapshot, state, enrollment)
            environment["environment_id"] = environment_id
            pending_snapshot = _check_top_level(
                snapshot, state, paths, allow_pending=reserved is not None and completed is None
            )
            mirrors, runs, scope_digest = await _historical_sources(
                connection, general_database, installation, environment, enrollment["sql_history_digest"], state
            )
            floors = _floors(mirrors, runs)
            material = _material(snapshot, archive, paths, allow_archived=handed_off, retired=completed is not None)
            approvals = _historical_approvals(
                material, environment, preparation, floors, state["native"]["preparation"]
            )
        except (AttributeError, KeyError, TypeError):
            raise NativeStateError("legacy handoff evidence does not have the expected shape; HOLD") from None
        recovery = LegacySnapshot(directory, snapshot.descriptor, state, expected_snapshot, ()).inventory()
        evidence = {
            "environment_id": environment_id,
            "import_id": import_id,
            "snapshot_digest": expected_snapshot,
            "enrollment_digest": enrollment_digest,
            "sql_history_digest": enrollment["sql_history_digest"],
            "legacy_scope_digest": scope_digest,
            "preparation_digest": digest(
                {
                    "environment": environment,
                    "preparation": preparation,
                    "credential_generation": enrollment["credential_generation"],
                }
            ),
            "legacy_recovery_digest": legacy_digest(recovery),
            "legacy_preparation_sha256": recovery["preparation_sha256"],
            "legacy_history_sha256": recovery["history_sha256"],
            "legacy_failed_runs": recovery["runs"],
            "sql_recovery": legacy_recovery_projection(state | {"native": state["native"] | {"runs": dict(runs)}}),
            "legacy_grant_floors_digest": digest(floors),
        }
        if reserved is None:
            await _reserve_environment(
                connection, environment, preparation, enrollment, floors, approvals, installation, import_id, evidence
            )
        else:
            _match_receipt(reserved, installation, import_id, "reserve-handoff", evidence)
        result = evidence | {"receipt_id": completion_id, "tombstone_digest": digest(tombstone)}
        if completed is not None:
            _match_receipt(completed, installation, completion_id, "complete-handoff", result)
            return result
        _require(await _handoff_marker(connection) == installation, "native SQL installation changed during handoff")
        _match_receipt(await _receipt(connection, import_id), installation, import_id, "reserve-handoff", evidence)
        _clear_archive_pending(archive, archived_names & pending)
        if pending_snapshot:
            _clear_archive_pending(snapshot.descriptor, {"state.json.pending"})
        if saved is None:
            _write_archive(archive, "legacy-state.json", raw)
        os.fsync(archive)
        snapshot._publish_handoff(
            environment_id=environment_id, import_id=import_id, reserved_snapshot_digest=expected_snapshot
        )
        os.fsync(snapshot.descriptor)
        for leaf, path in paths:
            if path.parent == directory:
                _archive_input(snapshot, archive, snapshot.descriptor, path.name, leaf, material[leaf])
            else:
                with private_directory(path.parent) as source:
                    _archive_input(snapshot, archive, source, path.name, leaf, material[leaf])
        _require(not _holds(snapshot.descriptor), "legacy HOLD appeared before handoff completion")
        await _finish_receipt(connection, installation, completion_id, "complete-handoff", result)
        return result
