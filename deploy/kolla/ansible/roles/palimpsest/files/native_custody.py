"""Controller-local, fail-closed checks for explicit native Kolla actions."""

import hashlib
import json
import os
import re
import secrets
import shlex
import ssl
import stat
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

API_UID = API_GID = 1000
DOCKER = ["docker", "--host", "unix:///var/run/docker.sock"]
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


class Refusal(Exception):
    pass


def require(condition, reason):
    if not condition:
        raise Refusal(reason)


def path_parts(path):
    parts = PurePosixPath(path).parts
    require(
        len(parts) > 1
        and parts[0] == "/"
        and PurePosixPath(path).as_posix() == path
        and ".." not in parts
        and not re.search(r"[:\x00-\x1f]", path),
        "unsafe native path",
    )
    return parts[1:]


def beneath(path, ancestor):
    return ancestor == "/" or path == ancestor or path.startswith(ancestor + "/")


def disjoint(path, others):
    path_parts(path)
    for other in filter(None, others):
        path_parts(other)
        require(not (beneath(path, other) or beneath(other, path)), "native paths overlap")


@contextmanager
def private_directory(path, uid, gid):
    parts = path_parts(path)
    fd = os.open("/", DIR_FLAGS)
    try:
        for part in parts:
            info = os.fstat(fd)
            require(info.st_uid == 0 and not info.st_mode & 0o022, "untrusted native ancestry")
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        require(
            (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, 0o700),
            "native directory must be owned by its consumer with mode 0700",
        )
        yield fd
    finally:
        os.close(fd)


def check_file(info, uid, gid):
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "native file is not single-link regular material")
    require(
        (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (uid, gid, 0o600),
        "native file must be owned by its consumer with mode 0600",
    )


def receipt(path, digest):
    with private_directory(str(PurePosixPath(path).parent), 0, 0) as directory:
        fd = os.open(path_parts(path)[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            check_file(os.fstat(stream.fileno()), 0, 0)
            data = stream.read(16385)
    require(
        len(data) <= 16384 and hashlib.sha256(data).hexdigest() == digest,
        "native custody receipt does not match the reviewed SHA-256",
    )
    record = json.loads(data)
    require(
        type(record.get("expires_at")) is int and record["expires_at"] > time.time(),
        "native custody receipt expired or malformed",
    )
    return record


def unescape_mount_field(value):
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), value)


def read_mounts():
    mounts = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        before, after = line.split(" - ", 1)
        _, _, device, root, target, options, *_ = before.split()
        filesystem, source, _ = after.split()
        mounts.append((device, *map(unescape_mount_field, (root, target, source)), filesystem, options))
    return mounts


def mount_for(path, mounts):
    matches = [mount for mount in mounts if beneath(path, mount[2])]
    require(matches, "native path has no observable filesystem")
    length = max(len(mount[2]) for mount in matches)
    matches = [mount for mount in matches if len(mount[2]) == length]
    require(len(matches) == 1, "native path has stacked mount aliases")
    return matches[0]


def no_nested_mount(path, mounts):
    require(
        not any(target != path and beneath(target, path) for _, _, target, *_ in mounts),
        "native path contains a child mount",
    )


def check_container_paths(config):
    disjoint(config["path"], [config["evidence"], *config["excluded"]])
    disjoint(config["evidence"], config["excluded"])


def filesystem_path(path, mount):
    _, root, target, *_ = mount
    return str(PurePosixPath(root) / path[len(target) :].lstrip("/"))


def storage(config):
    evidence = config["path"]
    disjoint(evidence, config["excluded"])
    mounts = read_mounts()
    observed = mount_for(evidence, mounts)
    device, root, target, source, kind, options = observed
    require(
        (target, source, root) == (evidence, config["source"], config["root"]),
        "receipt spool does not match the exact pre-provisioned mount",
    )
    require("rw" in options.split(","), "receipt spool mount is read-only")
    no_nested_mount(evidence, mounts)
    for other in filter(None, config["excluded"]):
        other_mount = mount_for(other, mounts)
        if device == other_mount[0] or (kind, source) == (other_mount[4], other_mount[3]):
            disjoint(root, [filesystem_path(other, other_mount)])
    record = receipt(config["receipt"], config["sha256"])
    controller = config["controller"]
    client = f"palimpsest-native-evidence-{controller}"
    require(
        re.fullmatch(r"[A-Za-z0-9._-]+", controller)
        and all(
            record.get(key) == value
            for key, value in {
                "controller": controller,
                "mount_path": evidence,
                "mount_source": source,
                "mount_root": root,
                "cephx_entity": f"client.{client}",
                "other_controllers_denied": True,
                "dedicated_pool": True,
            }.items()
        )
        and record.get("other_controllers_denied") is True
        and record.get("dedicated_pool") is True,
        "storage receipt does not prove exclusive controller CephX scope",
    )
    key_path = config["cephx_secretfile"]
    require(key_path == record.get("cephx_secretfile"), "storage receipt does not bind the CephX secret file")
    disjoint(key_path, [evidence, *config["excluded"]])
    with private_directory(str(PurePosixPath(key_path).parent), 0, 0) as directory:
        info = os.stat(path_parts(key_path)[-1], dir_fd=directory, follow_symlinks=False)
        check_file(info, 0, 0)
        require(0 < info.st_size <= 4096, "spool CephX secret file is empty or oversized")
    verify_mount_unit(evidence)
    if record.get("backing") == "cephfs":
        cephfs_path = record.get("cephfs_path", "")
        path_parts(cephfs_path)
        require(
            kind == "ceph"
            and root in {"/", cephfs_path}
            and record.get("encryption") == "osd-dmcrypt"
            and re.fullmatch(r"[A-Za-z0-9_.-]+", record.get("cephfs_pool", ""))
            and record.get("cephfs_pool") != config["publication_pool"]
            and record.get("cephfs_namespace") == client
            and source.startswith(client + "@")
            and source.endswith("=" + cephfs_path),
            "CephFS spool requires an encrypted dedicated pool and exact controller subvolume scope",
        )
    elif record.get("backing") == "ceph-rbd":
        block = Path("/sys/dev/block") / device
        slaves = list((block / "slaves").iterdir())
        require(
            kind in {"ext4", "xfs"}
            and root == "/"
            and record.get("encryption") == "rbd-luks"
            and record.get("rbd_exclusive_lock") is True
            and (block / "dm/uuid").read_text().startswith(("CRYPT-LUKS1-", "CRYPT-LUKS2-"))
            and len(slaves) == 1
            and re.fullmatch(r"rbd[0-9]+", slaves[0].name)
            and (slaves[0] / "device/pool").read_text().strip() == record.get("rbd_pool")
            and record.get("rbd_pool") != config["publication_pool"]
            and (slaves[0] / "device/name").read_text().strip() == record.get("rbd_image") == controller
            and int((slaves[0] / "device/features").read_text(), 0) & 4,
            "receipt spool requires an exclusive encrypted kernel Ceph RBD mapping",
        )
        # This sysfs record may embed the mapping's secret; never emit it.
        options = (slaves[0] / "device/config_info").read_text().split()[1].split(",")
        require(
            "exclusive" in options and f"name={client}" in options,
            "RBD device was not mapped exclusively with this controller's CephX identity",
        )
    else:
        raise Refusal("receipt spool requires encrypted CephFS or Ceph RBD")
    with private_directory(evidence, API_UID, API_GID) as fd:
        space = os.fstatvfs(fd)
        require(
            space.f_bavail * space.f_frsize >= config["min_free_bytes"] and space.f_favail >= 32,
            "receipt spool lacks bounded free space",
        )
        require(
            os.fstat(fd).st_dev == os.makedev(*(int(part) for part in device.split(":"))),
            "receipt spool mount changed during verification",
        )
        probe_write(fd)
    print(json.dumps({"device": device, "fs_type": kind, "source": source, "root": root}))


def verify_mount_unit(path):
    unit = run(["systemd-escape", "--path", "--suffix=mount", path]).decode().strip()
    require(
        run(["systemctl", "show", unit, "--property=Where", "--value"]).decode().strip() == path,
        "receipt spool is not managed by the expected systemd mount unit",
    )
    for prop in ("After", "Requires"):
        # systemd quotes names containing escapes such as \x2d, doubling the backslash.
        dependencies = shlex.split(
            run(["systemctl", "show", "docker.service", "--property=" + prop, "--value"]).decode()
        )
        require(unit in dependencies, "Docker must require the receipt mount before starting")


def probe_write(fd):
    name = ".native-storage-probe-" + secrets.token_hex(16)
    gid, uid = os.getegid(), os.geteuid()
    os.setegid(API_GID)
    try:
        os.seteuid(API_UID)
        try:
            probe = os.open(name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=fd)
            try:
                os.write(probe, b"native-storage-probe\n")
                os.fsync(probe)
                os.fsync(fd)
            finally:
                os.close(probe)
                os.unlink(name, dir_fd=fd)
                os.fsync(fd)
        finally:
            os.seteuid(uid)
    finally:
        os.setegid(gid)


def check_tree(config):
    root = config["path"]
    owner = config["owner"]
    disjoint(root, config["excluded"])
    mounts = read_mounts()
    no_nested_mount(root, mounts)
    mount = mount_for(root, mounts)
    require(
        mount[4] in {"ext4", "xfs", "btrfs", "zfs"} and not mount[3].startswith("/dev/rbd"),
        "native static material requires a controller-local filesystem",
    )
    for other in filter(None, config["excluded"]):
        other_mount = mount_for(other, mounts)
        if mount[0] == other_mount[0]:
            disjoint(filesystem_path(root, mount), [filesystem_path(other, other_mount)])
    paths = {tuple(path_parts("/" + name)) for name in config["files"]}
    directories = {name[:depth] for name in paths for depth in range(1, len(name))}

    def visit(fd, prefix):
        for name in os.listdir(fd):
            relative = (*prefix, name)
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if relative in directories:
                require(
                    stat.S_ISDIR(info.st_mode)
                    and (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) == (owner, owner, 0o700),
                    "unsafe native credential subdirectory",
                )
                child = os.open(name, DIR_FLAGS, dir_fd=fd)
                try:
                    visit(child, relative)
                finally:
                    os.close(child)
            else:
                require(relative in paths, "unexpected file in native credential tree")
                check_file(info, owner, owner)
                paths.remove(relative)

    with private_directory(root, owner, owner) as fd:
        visit(fd, ())
    require(config["allow_missing"] or not paths, "native credential tree is incomplete")


def run(command):
    return subprocess.run(command, capture_output=True, check=True, timeout=15).stdout


def docker_state(config):
    security = json.loads(run([*DOCKER, "info", "--format", "{{json .SecurityOptions}}"]))
    require(
        isinstance(security, list) and not any("rootless" in flag or "userns" in flag for flag in security),
        "native controller requires Docker without a remapped API UID",
    )
    if config["operation"] == "api":
        return
    record = receipt(config["receipt"], config["sha256"])
    require(
        record.get("controllers") == config["controllers"]
        and record.get("legacy_writers_excluded") is True
        and record.get("maintenance_barrier") is True,
        "maintenance receipt does not prove complete inventory and legacy exclusion",
    )
    if config["operation"] == "stage":
        require(
            record.get("no_bound_open_runs_or_effects") is True,
            "credential staging requires no retained, held or unsettled work",
        )
    for line in run([*DOCKER, "ps", "--all", "--no-trunc", "--format", "{{json .}}"]).splitlines():
        entry = json.loads(line)
        if (
            any(
                "palimpsest" in entry[key].lower() and "hub" in entry[key].lower() and "api" in entry[key].lower()
                for key in ("Names", "Image", "Labels")
            )
            or entry["Names"] == config["container"]
            or "palimpsest_hub.main:app" in entry.get("Command", "")
        ):
            require(entry["State"] in {"created", "exited", "dead"}, "Palimpsest API container is not stopped")
            environment = json.loads(run([*DOCKER, "inspect", "--format", "{{json .Config.Env}}", entry["ID"]]))
            settings = dict(value.split("=", 1) for value in (environment or []) if "=" in value)
            profiles = json.loads(settings.get("PALIMPSEST_HUB_NATIVE_PROFILES") or "{}")
            require(
                isinstance(profiles, dict) and all(isinstance(profile, dict) for profile in profiles.values()),
                "stopped API has malformed native profile settings",
            )
            require(
                settings.get("PALIMPSEST_HUB_NATIVE_SQL_ENABLED", "").lower() in {"", "false", "0"}
                and not any(p.get("enabled", True) is not False for p in profiles.values()),
                "stopped API still carries enabled native configuration",
            )
    print(json.dumps({"barrier_sha256": config["sha256"], "observed_unix": int(time.time())}))


def verify_certificates(config):
    root = Path(config["path"])
    ca = root / "ca.pem"
    cert = root / "server.pem" if config["preparer"] else ca
    key = root / "server.key" if config["preparer"] else root / "ca.key"
    openssl = ["openssl"]
    now = time.time()
    for candidate, max_days in [(ca, 30)] + ([(cert, 7)] if config["preparer"] else []):
        dates = dict(
            line.split(b"=", 1)
            for line in run(
                [
                    *openssl,
                    "x509",
                    "-in",
                    str(candidate),
                    "-noout",
                    "-dates",
                ]
            ).splitlines()
        )
        start, end = [ssl.cert_time_to_seconds(dates[field].decode()) for field in (b"notBefore", b"notAfter")]
        require(
            start <= now and end - now >= 48 * 3600 and end - start <= max_days * 86400,
            "native certificate is not current or outside its validity bounds",
        )
    ca_usage = run([*openssl, "x509", "-in", str(ca), "-noout", "-ext", "basicConstraints,keyUsage"])
    require(b"CA:TRUE" in ca_usage and b"Certificate Sign" in ca_usage, "native CA cannot sign certificates")
    purpose = "sslserver" if config["preparer"] else "any"
    command = [*openssl, "verify", "-check_ss_sig", "-CAfile", str(ca), "-purpose", purpose]
    if config["preparer"]:
        command.extend(["-verify_hostname", "palimpsest-bootstrap", "-verify_ip", "127.0.0.1"])
        leaf_usage = run(
            [*openssl, "x509", "-in", str(cert), "-noout", "-ext", "basicConstraints,extendedKeyUsage,subjectAltName"]
        )
        require(
            b"CA:FALSE" in leaf_usage
            and b"TLS Web Server Authentication" in leaf_usage
            and re.search(rb"DNS:palimpsest-bootstrap(?:,|\s|$)", leaf_usage)
            and re.search(rb"IP Address:127\.0\.0\.1(?:,|\s|$)", leaf_usage),
            "native worker certificate does not have the dedicated server purpose",
        )
    run([*command, str(cert)])
    require(
        run([*openssl, "x509", "-in", str(cert), "-noout", "-pubkey"])
        == run([*openssl, "pkey", "-in", str(key), "-passin", "pass:", "-pubout"]),
        "native certificate and key do not match",
    )


def main():
    action = sys.argv[1]
    config = json.loads(sys.argv[2])
    try:
        probes = {
            "storage": storage,
            "tree": check_tree,
            "docker": docker_state,
            "certs": verify_certificates,
            "container-paths": check_container_paths,
        }
        probes[action](config)
    except Refusal as error:
        sys.exit(str(error))
    except (OSError, ValueError, TypeError, KeyError, IndexError, subprocess.SubprocessError):
        sys.exit("native custody probe could not verify the required local evidence")


if __name__ == "__main__":
    main()
