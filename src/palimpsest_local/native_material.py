"""Offline native key custody. Preparation never receives the CA signing key."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import ssl
import stat
import subprocess
import tempfile
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .cloud_env import CloudEnvError
from .nova_bootstrap_service import BootstrapError, create_ca, issue_server_certificate

IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", re.ASCII)


@contextmanager
def private_directory(path: Path):
    if not path.is_absolute() or ".." in path.parts or path == path.parent:
        raise CloudEnvError("native private directory must be canonical and absolute")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    descriptor = os.open("/", flags)
    try:
        for component in path.parts[1:]:
            child = os.open(component, flags, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
            info = os.fstat(descriptor)
            if info.st_uid not in (0, os.geteuid()) or info.st_mode & 0o022:
                raise CloudEnvError("native private path has untrusted ancestry")
        if (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (os.geteuid(), os.getegid(), 0o700):
            raise CloudEnvError("native private directory must belong to this UID/GID and have mode 0700")
        yield descriptor
    finally:
        os.close(descriptor)


def read_private_at(directory: int, name: str, *, maximum: int) -> bytes:
    if name in {"", ".", ".."} or "/" in name:
        raise CloudEnvError("invalid native private file name")
    descriptor = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(descriptor)
        if (
            not stat.S_ISREG(before.st_mode)
            or (before.st_uid, before.st_gid, before.st_nlink, stat.S_IMODE(before.st_mode))
            != (os.geteuid(), os.getegid(), 1, 0o600)
            or not 0 < before.st_size <= maximum
        ):
            raise CloudEnvError("unsafe native private file")
        data = stream.read(maximum + 1)
        after = os.fstat(descriptor)
        if len(data) != before.st_size or (before.st_mtime_ns, before.st_ctime_ns) != (
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise CloudEnvError("native private file changed during read")
        return data


def write_private_at(directory: int, name: str, data: bytes, *, replace: bool = False) -> None:
    if name in {"", ".", ".."} or "/" in name:
        raise CloudEnvError("invalid native private file name")
    temporary = f".native-{secrets.token_hex(16)}.tmp"
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if replace:
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        else:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass
        os.fsync(directory)


def private_bytes(path: Path, *, maximum: int = 64 * 1024) -> bytes:
    with private_directory(path.parent) as directory:
        return read_private_at(directory, path.name, maximum=maximum)


def _command(*argv: str, input_data: bytes | None = None) -> bytes:
    try:
        return subprocess.run(argv, input=input_data, capture_output=True, check=True, timeout=15).stdout
    except (OSError, subprocess.SubprocessError):
        raise CloudEnvError("native material validation command failed") from None


def worker_public_key(private_key: bytes) -> bytes:
    """Derive the public key from an unencrypted worker private key."""
    with tempfile.TemporaryDirectory(prefix="plm-worker-key-") as stage:
        key = Path(stage) / "worker.key"
        key.touch(mode=0o600)
        key.write_bytes(private_key)
        output = _command("ssh-keygen", "-y", "-P", "", "-f", str(key)).split()
    if len(output) < 2 or output[0] != b"ssh-ed25519":
        raise CloudEnvError("native worker SSH key must be Ed25519")
    return b" ".join(output[:2]) + b"\n"


def stage_worker_key(source: Path, destination: Path, *, sealed_public: str | None) -> None:
    try:
        material = private_bytes(source)
        public = worker_public_key(material)
        if sealed_public is not None and public.split() != sealed_public.encode().split()[:2]:
            raise CloudEnvError("native worker key differs from the original provider keypair; HOLD")
        with private_directory(destination.parent) as directory:
            for name, data in ((destination.name, material), (destination.name + ".pub", public)):
                try:
                    prior = read_private_at(directory, name, maximum=64 * 1024)
                except FileNotFoundError:
                    write_private_at(directory, name, data)
                else:
                    if prior != data:
                        raise CloudEnvError("native worker key files conflict with existing local custody; HOLD")
    except OSError:
        raise CloudEnvError("native worker key staging failed") from None


def _validity(cert: bytes, *, now: datetime, maximum_days: int, minimum_seconds: int) -> tuple[int, int]:
    dates = _command("openssl", "x509", "-noout", "-startdate", "-enddate", input_data=cert).decode("ascii")
    try:
        start, end = [
            datetime.fromtimestamp(ssl.cert_time_to_seconds(line.split("=", 1)[1]), UTC) for line in dates.splitlines()
        ]
    except (ValueError, IndexError, OverflowError):
        raise CloudEnvError("native certificate validity is malformed") from None
    if not (start <= now < end and end - start <= timedelta(days=maximum_days)) or (
        end - now <= timedelta(seconds=minimum_seconds)
    ):
        raise CloudEnvError("native certificate validity does not cover the permitted window")
    return int(start.timestamp()), int(end.timestamp())


def _preparer_tls(directory: Path, *, minimum_seconds: int) -> tuple[dict[str, bytes], dict[str, str], dict[str, int]]:
    """Read and validate the preparer-only chain, leaf and private worker leaf key."""
    with private_directory(directory) as held:
        material = {
            name: read_private_at(held, name, maximum=64 * 1024) for name in ("ca.pem", "server.pem", "server.key")
        }
    now = datetime.now(UTC)
    validity = {}
    for name, label, days in (("ca.pem", "ca", 30), ("server.pem", "leaf", 7)):
        if (
            re.fullmatch(
                rb"-----BEGIN CERTIFICATE-----\r?\n(?:[A-Za-z0-9+/=]+\r?\n)+-----END CERTIFICATE-----\s*",
                material[name],
            )
            is None
        ):
            raise CloudEnvError("native worker TLS needs exactly one PEM certificate per file")
        start, end = _validity(material[name], now=now, maximum_days=days, minimum_seconds=minimum_seconds)
        validity[f"{label}_not_before_unix"] = start
        validity[f"{label}_not_after_unix"] = end
    # Verify the exact bytes that will be installed; no trust store or ambient CA fallback.
    with tempfile.TemporaryDirectory(prefix="plm-leaf-check-") as temp:
        ca, leaf = (Path(temp) / name for name in ("ca.pem", "server.pem"))
        ca.write_bytes(material[ca.name])
        leaf.write_bytes(material[leaf.name])
        _command(
            "openssl",
            "verify",
            "-trusted",
            str(ca),
            "-purpose",
            "sslserver",
            "-verify_hostname",
            "palimpsest-bootstrap",
            "-verify_ip",
            "127.0.0.1",
            str(leaf),
        )
    leaf_pub = _command("openssl", "x509", "-noout", "-pubkey", input_data=material["server.pem"])
    key_pub = _command("openssl", "pkey", "-passin", "pass:", "-pubout", input_data=material["server.key"])
    if leaf_pub != key_pub:
        raise CloudEnvError("native worker certificate and private key do not match")
    fingerprints = {
        name: hashlib.sha256(_command("openssl", "x509", "-outform", "DER", input_data=material[name])).hexdigest()
        for name in ("ca.pem", "server.pem")
    }
    return material, fingerprints, validity


def preparer_tls(directory: Path, *, minimum_seconds: int = 48 * 3600) -> tuple[dict[str, bytes], dict[str, str]]:
    material, fingerprints, _ = _preparer_tls(directory, minimum_seconds=minimum_seconds)
    return material, fingerprints


def generate(
    profile: str,
    generation: str,
    key_id: str,
    output: Path,
    *,
    preparer: Path | None = None,
    reuse_worker_ssh_key: Path | None = None,
) -> None:
    """Write new keys into offline custody, optionally staging the separate preparer tuple."""
    if any(not IDENTIFIER.fullmatch(value) for value in (profile, generation, key_id)):
        raise CloudEnvError("native material profile, generation and key ID must be bounded identifiers")
    if preparer is not None and (
        preparer == output.parent or preparer in output.parents or output.parent in preparer.parents
    ):
        raise CloudEnvError("native preparer and offline custody paths must be disjoint")
    try:
        with tempfile.TemporaryDirectory(prefix="plm-native-material-") as temp:
            stage = Path(temp).resolve()
            ca_dir, leaf_dir = stage / "ca", stage / "leaf"
            ca_dir.mkdir(mode=0o700)
            leaf_dir.mkdir(mode=0o700)
            worker = stage / "worker.key"
            if reuse_worker_ssh_key is None:
                _command("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(worker))
            else:
                material = private_bytes(reuse_worker_ssh_key)
                worker_public_key(material)
                worker.touch(mode=0o600)
                worker.write_bytes(material)
            ca = create_ca(ca_dir)
            leaf = issue_server_certificate(leaf_dir, ca["cert_file"], ca["key_file"])
            keys = {
                "worker_ssh_private_key": worker,
                "ca_cert": Path(ca["cert_file"]),
                "ca_key": Path(ca["key_file"]),
                "server_cert": Path(leaf["cert_file"]),
                "server_key": Path(leaf["key_file"]),
            }
            fragment = {
                f"palimpsest_native_{kind}": {profile: {generation: path.read_text(encoding="ascii")}}
                for kind, path in keys.items()
            }
            fragment["palimpsest_native_journal_key"] = {key_id: secrets.token_hex(32)}
            with private_directory(output.parent) as base:
                # JSON is a YAML subset and keeps the private PEM strings byte-exact.
                write_private_at(base, output.name, (json.dumps(fragment, indent=2, sort_keys=True) + "\n").encode())
            if preparer is not None:
                with private_directory(preparer) as target:
                    for name, kind in (
                        ("ca.pem", "ca_cert"),
                        ("server.pem", "server_cert"),
                        ("server.key", "server_key"),
                        ("worker-ssh.key", "worker_ssh_private_key"),
                    ):
                        write_private_at(target, name, keys[kind].read_bytes())
    except (BootstrapError, OSError):
        raise CloudEnvError("native material generation or private publication failed") from None


def _unique_json(raw: bytes) -> object:
    def pairs(items):
        value = {}
        for key, child in items:
            if key in value:
                raise ValueError
            value[key] = child
        return value

    return json.loads(raw, object_pairs_hook=pairs)


def require_offline_barrier(barrier_file: Path, probe_file: Path, reviewed_digest: str) -> tuple[str, ...]:
    """Mirror the Hub maintenance proof for local commands that must not import the Hub."""
    try:
        raw = private_bytes(barrier_file, maximum=16384)
        barrier_digest = hashlib.sha256(raw).hexdigest()
        barrier = _unique_json(raw)
        probe = _unique_json(private_bytes(probe_file, maximum=16384))
        now = int(datetime.now(UTC).timestamp())
        if (
            reviewed_digest != barrier_digest
            or not isinstance(barrier, dict)
            or not isinstance(probe, dict)
            or set(probe)
            != {"schema", "barrier_sha256", "controllers", "observed_unix", "api_stopped", "native_disabled"}
            or probe["schema"] != "palimpsest.native-drain-probe.v1"
            or probe["barrier_sha256"] != barrier_digest
            or probe["api_stopped"] is not True
            or probe["native_disabled"] is not True
            or barrier["legacy_writers_excluded"] is not True
            or barrier["maintenance_barrier"] is not True
            or type(barrier["expires_at"]) is not int
            or type(probe["observed_unix"]) is not int
            or not 0 <= now - probe["observed_unix"] <= 300
            or now >= barrier["expires_at"]
        ):
            raise ValueError
        controllers = barrier["controllers"]
        if (
            not isinstance(controllers, list)
            or len(controllers) != 3
            or any(not isinstance(item, str) or not item or len(item) > 128 for item in controllers)
            or controllers != sorted(set(controllers))
            or controllers != probe["controllers"]
        ):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError, RecursionError, CloudEnvError):
        raise CloudEnvError(
            "native offline operation requires current proof of all three stopped API controllers"
        ) from None
    return tuple(controllers)


def add_parser(admin_commands) -> None:
    native = admin_commands.add_parser("native", help="offline operator native material and state operations")
    commands = native.add_subparsers(dest="native_admin_operation", required=True)
    material = commands.add_parser("material", help="generate new native material into private operator custody")
    material.add_argument("--profile", required=True, help="exact operator native profile alias")
    material.add_argument("--generation", required=True, help="new credential generation ID")
    material.add_argument("--journal-key-id", required=True, help="new native journal key ID")
    material.add_argument("--output", type=Path, required=True, help="new private Kolla passwords YAML fragment")
    material.add_argument("--preparer-dir", type=Path, help="separate private directory for worker-only material")
    material.add_argument("--reuse-worker-ssh-key", type=Path, help="existing private Ed25519 worker key to retain")
    inventory = commands.add_parser("inventory", help="read exact legacy recovery digests without writing state")
    inventory.add_argument("directory", type=Path, help="exact private standalone environment directory")
    schema = commands.add_parser("schema", help="explicit offline MariaDB schema maintenance")
    schema_commands = schema.add_subparsers(dest="native_schema_operation", required=True)
    bootstrap = schema_commands.add_parser(
        "bootstrap", help="add offline native ledgers to an empty dedicated database"
    )
    probe = schema_commands.add_parser(
        "install-copy-probe", help="install the ordinary Hub migration inspector without bootstrapping native state"
    )
    observe = schema_commands.add_parser(
        "observe-copy-drain", help="read local stopped-writer state for the reviewed ordinary Hub copy inventory"
    )
    upgrade = schema_commands.add_parser(
        "upgrade-binding", help="add the SQL profile binding to an active ledger and reinstall bound routines"
    )
    upgrade.add_argument(
        "--qualification-file", type=Path, required=True, help="private exact activation qualification JSON"
    )
    upgrade.add_argument(
        "--qualification-sha256", required=True, help="sha256: digest recorded by the activation receipt"
    )
    rotation_upgrade = schema_commands.add_parser(
        "upgrade-rotation", help="reinstall the preparation and package rotation routines on an active bound ledger"
    )
    for command in (bootstrap, probe, upgrade, rotation_upgrade):
        command.add_argument("--connection-file", type=Path, required=True, help="private MariaDB DDL account settings")
        command.add_argument("--ordinary-database", required=True, help="exact ordinary Hub database")
        command.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
        command.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
        command.add_argument(
            "--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes"
        )
        command.add_argument(
            "--probe-file", type=Path, required=True, help="private current all-controller drain receipt"
        )
    for command in (probe, observe):
        command.add_argument(
            "--inventory-file", type=Path, required=True, help="private reviewed ordinary writer inventory"
        )
        command.add_argument(
            "--inventory-sha256", required=True, help="reviewed lowercase SHA-256 of exact inventory bytes"
        )
    observe.add_argument("--ordinary-database", required=True, help="exact ordinary Hub database")
    observe.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    observe.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    observe.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    history = commands.add_parser("import", help="inventory or reserve historical SQL instance and resume identities")
    history.add_argument("--connection-file", type=Path, required=True, help="private offline MariaDB import settings")
    history.add_argument("--ordinary-database", required=True, help="exact source ordinary Hub database")
    history.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    history.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    history.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    history.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    history.add_argument("--import-id", help="immutable import receipt UUID; omit for read-only SQL inventory")
    history.add_argument("--history-sha256", help="reviewed SQL history digest required when reserving identities")
    enroll = commands.add_parser("enroll", help="hand off a prepared standalone environment to disabled native SQL")
    enroll.add_argument("directory", type=Path, help="exact private standalone environment directory")
    enroll.add_argument("--connection-file", type=Path, required=True, help="private offline MariaDB import settings")
    enroll.add_argument("--ordinary-database", required=True, help="exact source ordinary Hub database")
    enroll.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    enroll.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    enroll.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    enroll.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    enroll.add_argument("--enrollment-file", type=Path, required=True, help="private reviewed native enrollment JSON")
    enroll.add_argument("--enrollment-sha256", required=True, help="reviewed sha256: digest of exact enrollment bytes")
    enroll.add_argument("--environment-id", required=True, help="exact new native SQL environment UUID")
    enroll.add_argument("--import-id", required=True, help="immutable handoff reservation UUID; reuse for exact replay")
    activate = commands.add_parser(
        "activate", help="activate completed native handoffs under a reviewed offline barrier"
    )
    activate.add_argument(
        "--connection-file", type=Path, required=True, help="private offline MariaDB activation settings"
    )
    activate.add_argument("--ordinary-database", required=True, help="exact source ordinary Hub database")
    activate.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    activate.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    activate.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    activate.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    activate.add_argument(
        "--qualification-file", type=Path, required=True, help="private reviewed activation evidence JSON"
    )
    activate.add_argument(
        "--qualification-sha256", required=True, help="reviewed sha256: digest of exact qualification bytes"
    )
    activate.add_argument("--receipt-id", required=True, help="immutable SQL activation receipt UUID")
    bind = commands.add_parser("bind-manifest", help="bind one exact published image to a drained native profile")
    bind.add_argument("--connection-file", type=Path, required=True, help="private named native operator settings")
    bind.add_argument(
        "--inspector-connection-file", type=Path, required=True, help="private drained-session inspector settings"
    )
    bind.add_argument("--ordinary-database", required=True, help="exact ordinary Hub database")
    bind.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    bind.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    bind.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    bind.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    bind.add_argument("--environment-id", required=True, help="exact native SQL environment UUID")
    bind.add_argument("--image-id", required=True, help="exact published image UUID")
    bind.add_argument("--receipt-id", required=True, help="immutable manifest binding receipt UUID")
    bind.add_argument("--profile-file", type=Path, required=True, help="private reviewed new native profile JSON")
    bind.add_argument("--profile-sha256", required=True, help="sha256: digest of exact new profile bytes")
    bind.add_argument("--old-profile-file", type=Path, required=True, help="private current bound native profile JSON")
    bind.add_argument("--old-profile-sha256", required=True, help="sha256: digest of exact current profile bytes")
    rotate = commands.add_parser("rotate-journal-key", help="initialize or rotate the native journal key under drain")
    rotate.add_argument("--connection-file", type=Path, required=True, help="private native admin account settings")
    rotate.add_argument(
        "--inspector-connection-file", type=Path, required=True, help="private drained-session inspector settings"
    )
    rotate.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    rotate.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    rotate.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    rotate.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    rotate.add_argument("--installation-id", required=True, help="exact native installation UUID")
    rotate.add_argument("--expected-epoch", type=int, required=True, help="exact current native SQL key epoch")
    rotate.add_argument("--key-id", required=True, help="reviewed Kolla journal key ID; never key material")
    rotate.add_argument("--receipt-id", required=True, help="immutable key rotation receipt UUID")
    recover = commands.add_parser("recovery-digests", help="read the current SQL recovery proof for an approval")
    recover.add_argument("environment_id", help="exact native SQL environment UUID")
    recover.add_argument("--connection-file", type=Path, required=True, help="private native admin account settings")
    cleanup = commands.add_parser(
        "authorize-held-cleanup", help="authorize one original-caller cleanup of exact held resources"
    )
    cleanup.add_argument("environment_id", help="exact native environment UUID")
    cleanup.add_argument("operation_id", help="exact original held operation UUID")
    cleanup.add_argument("--fence", type=int, required=True, help="exact original fence generation")
    cleanup.add_argument("--review-receipt", required=True, help="exact prior HOLD reconciliation receipt")
    cleanup.add_argument("--receipt-id", required=True, help="immutable cleanup authorization receipt UUID")
    cleanup.add_argument("--grant-id", required=True, help="exact original or linked cleanup grant ID")
    cleanup.add_argument("--grant-digest", required=True, help="exact immutable cleanup grant digest")
    cleanup.add_argument("--enrollment-review-evidence", help="reviewed exact enrollment custody evidence digest")
    cleanup.add_argument("--carrier-review-evidence", help="reviewed exact carrier process and staging evidence digest")
    cleanup.add_argument(
        "--plan-file", type=Path, required=True, help="private reviewed HOLD plan with complete resource evidence"
    )
    cleanup.add_argument("--plan-sha256", required=True, help="sha256: digest of exact reviewed plan bytes")
    cleanup.add_argument(
        "--connection-file", type=Path, required=True, help="private individually authenticated operator settings"
    )
    for action, help_text in (
        ("release-no-call-hold", "release a reviewed predispatch HOLD without touching provider resources"),
        ("reconcile-hold", "record reviewed native outcome evidence or release a proven terminal HOLD"),
    ):
        release = commands.add_parser(action, help=help_text)
        release.add_argument("environment_id", help="exact native environment UUID")
        release.add_argument("operation_id", help="exact original operation UUID")
        release.add_argument("--fence", type=int, required=True, help="exact durable fence generation")
        release.add_argument("--receipt-id", required=True, help="immutable reconciliation receipt UUID")
        release.add_argument(
            "--process-evidence", required=True, help="SHA-256 reference to executor termination evidence"
        )
        release.add_argument(
            "--review-evidence", required=True, help="SHA-256 reference to the retained operator review"
        )
        release.add_argument(
            "--connection-file", type=Path, required=True, help="private individually authenticated operator settings"
        )
        if action == "reconcile-hold":
            release.add_argument("--plan-file", type=Path, required=True, help="private reviewed reconciliation JSON")
            release.add_argument("--plan-sha256", required=True, help="sha256: digest of the exact reviewed plan bytes")
            release.add_argument(
                "--spool-directory", type=Path, help="exact mounted receipt directory from the originating controller"
            )
            release.add_argument(
                "--spool-mount-file", type=Path, help="private reviewed mount binding for the originating spool"
            )
    preparation = commands.add_parser("preparation-evidence", help="read the current SQL preparation pins")
    preparation.add_argument("environment_id", help="exact native SQL environment UUID")
    preparation.add_argument("--connection-file", type=Path, required=True, help="private native admin settings")
    rotation = commands.add_parser(
        "rotate-preparation", help="commit a reviewed offline worker TLS or package rotation"
    )
    rotation.add_argument("--connection-file", type=Path, required=True, help="private named native operator settings")
    rotation.add_argument(
        "--inspector-connection-file", type=Path, required=True, help="private writer inspector settings"
    )
    rotation.add_argument("--ordinary-user", required=True, help="exact ordinary Hub runtime database login")
    rotation.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    rotation.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    rotation.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    rotation.add_argument("--receipt-id", required=True, help="immutable preparation rotation receipt UUID")
    rotation.add_argument("--rotation-file", type=Path, required=True, help="private preparer rotation evidence")
    rotation.add_argument("--rotation-sha256", required=True, help="sha256: digest of exact reviewed rotation bytes")
    rotation.add_argument(
        "--new-profile-file", type=Path, required=True, help="private reviewed native profile JSON object"
    )
    worker = commands.add_parser(
        "rotate-worker-tls", help="install verified worker TLS only with current proof of the offline barrier"
    )
    worker.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    worker.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    worker.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    worker.add_argument(
        "--preparation-file", type=Path, required=True, help="reviewed private SQL preparation evidence"
    )
    worker.add_argument(
        "--preparation-sha256", required=True, help="sha256: digest of exact preparation evidence bytes"
    )
    worker.add_argument("--worker-ssh-key", type=Path, required=True, help="exact enrolled private worker SSH key")
    worker.add_argument("--worker-tls-dir", type=Path, required=True, help="private new worker CA, leaf and key")
    worker.add_argument("--worker-cloud", required=True, help="clouds.yaml cloud for the enrolled OpenStack identity")
    worker.add_argument("--generation", required=True, help="new preparation generation")
    worker.add_argument("--credential-generation", required=True, help="new credential generation")
    worker.add_argument("--output", type=Path, required=True, help="new private rotation evidence file")
    package = commands.add_parser(
        "rotate-worker-package",
        help="install this palimpsest_local package on the drained worker with current proof of the offline barrier",
    )
    package.add_argument("--barrier-file", type=Path, required=True, help="private reviewed operator drain barrier")
    package.add_argument("--barrier-sha256", required=True, help="reviewed lowercase SHA-256 of drain barrier bytes")
    package.add_argument("--probe-file", type=Path, required=True, help="private current all-controller drain receipt")
    package.add_argument(
        "--preparation-file", type=Path, required=True, help="reviewed private SQL preparation evidence"
    )
    package.add_argument(
        "--preparation-sha256", required=True, help="sha256: digest of exact preparation evidence bytes"
    )
    package.add_argument("--worker-ssh-key", type=Path, required=True, help="exact enrolled private worker SSH key")
    package.add_argument("--worker-cloud", required=True, help="clouds.yaml cloud for the enrolled OpenStack identity")
    package.add_argument("--generation", required=True, help="new preparation generation")
    package.add_argument(
        "--package-sha256", required=True, help="reviewed lowercase SHA-256 of the Hub image palimpsest_local archive"
    )
    package.add_argument("--output", type=Path, required=True, help="new private rotation evidence file")
    grant = commands.add_parser("grant", help="manage immutable native SQL approvals")
    grant_commands = grant.add_subparsers(dest="native_grant_operation", required=True)
    for action, help_text in (
        ("register", "register an immutable native approval without selecting it"),
        ("select", "select an eligible native approval after the environment drains"),
        ("suspend", "block new non-cleanup effects under this approval"),
        ("revoke", "permanently block new non-cleanup effects under this approval"),
    ):
        command = grant_commands.add_parser(action, help=help_text)
        command.add_argument("environment_id", help="exact native SQL environment UUID")
        command.add_argument("grant_id", help="exact immutable native SQL grant ID")
        command.add_argument(
            "--connection-file", type=Path, required=True, help="private native admin account settings"
        )
        if action == "register":
            command.add_argument(
                "--grant-file", type=Path, required=True, help="reviewed private native SQL approval JSON"
            )


def dispatch(args) -> int:
    if args.native_admin_operation == "material":
        generate(
            args.profile,
            args.generation,
            args.journal_key_id,
            args.output,
            preparer=args.preparer_dir,
            reuse_worker_ssh_key=args.reuse_worker_ssh_key,
        )
        return 0
    if args.native_admin_operation == "rotate-worker-tls":
        from .nova_native_cloud import rotate_worker_tls

        require_offline_barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
        rotate_worker_tls(
            preparation_path=args.preparation_file,
            expected_digest=args.preparation_sha256,
            worker_ssh_key=args.worker_ssh_key,
            worker_tls_dir=args.worker_tls_dir,
            cloud=args.worker_cloud,
            generation=args.generation,
            credential_generation=args.credential_generation,
            output=args.output,
        )
        return 0
    if args.native_admin_operation == "rotate-worker-package":
        from .nova_native_cloud import rotate_worker_package

        require_offline_barrier(args.barrier_file, args.probe_file, args.barrier_sha256)
        rotate_worker_package(
            preparation_path=args.preparation_file,
            expected_digest=args.preparation_sha256,
            worker_ssh_key=args.worker_ssh_key,
            cloud=args.worker_cloud,
            generation=args.generation,
            package_sha256=args.package_sha256,
            output=args.output,
        )
        return 0
    import asyncio

    try:
        from palimpsest_hub.native_state_admin import run
    except ModuleNotFoundError as error:
        if error.name != "palimpsest_hub":
            raise
        raise CloudEnvError("native SQL administration requires the matching Hub package") from None
    print(json.dumps(asyncio.run(run(args)), sort_keys=True))
    return 0
