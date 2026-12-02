"""Git build-source admission and bounded fetch into Hub scratch storage.

HTTPS only, no userinfo, a 40-hex revision, an operator host allow-list (default
deny), and public DNS answers with the first address pinned for the connection.
"""

from __future__ import annotations

import base64
import errno
import ipaddress
import os
import re
import selectors
import shutil
import socket
import subprocess
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from threading import BoundedSemaphore
from time import monotonic
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator

from palimpsest_hub.services.git_provider_auth import repository_parts

_SHA = re.compile(r"^[0-9a-f]{40}$")
_TREE_OBJECT_ID = re.compile(rb"[0-9a-f]{40}")
_HOST = re.compile(r"^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$")
MAX_BYTES = 256 * 1024 * 1024
MAX_FILES = 50_000
FETCH_TIMEOUT = 300
_FETCH_SLOTS = BoundedSemaphore(2)
_TREE_RECORD_LIMIT = 8192
_TREE_OUTPUT_LIMIT = 32 * 1024 * 1024
_VERSION = re.compile(rb"git version (\d{1,5})\.(\d{1,5})(?:[.\s-]|$)")


class GitSourceError(ValueError):
    def __init__(self, code: str, detail: str):
        self.code = code
        super().__init__(f"{code}: {detail}")


class GitBuildRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    repo_url: str = Field(min_length=1, max_length=2048)
    revision: str
    dockerfile_path: str = Field(default="Dockerfile", min_length=1, max_length=1024)
    context_subdir: str = Field(default=".", min_length=1, max_length=1024)
    credential_ref: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")

    @field_validator("revision")
    @classmethod
    def pinned(cls, value: str) -> str:
        value = value.lower()
        if not _SHA.fullmatch(value):
            raise ValueError("revision must be a full 40-character commit SHA")
        return value

    @field_validator("dockerfile_path", "context_subdir")
    @classmethod
    def relative(cls, value: str) -> str:
        path = PurePosixPath(value)
        if path.is_absolute() or ".." in path.parts or "\x00" in value or "\\" in value:
            raise ValueError("path must be relative and stay inside the repository")
        return path.as_posix()


@dataclass(frozen=True, slots=True)
class PinnedSource:
    url: str
    host: str
    port: int
    address: str
    revision: str


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def default_resolver(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [item[4][0] for item in infos]


def host_allowed(host: str, port: int, allowed_hosts: Iterable[str]) -> bool:
    """Match a normalized host against exact HTTPS host or host/port entries."""
    for item in allowed_hosts:
        name, sep, explicit_port = item.lower().rpartition(":")
        if (name if sep else explicit_port).rstrip(".") == host and (
            explicit_port == str(port) if sep else port == 443
        ):
            return True
    return False


def validate(
    request: GitBuildRequest,
    allowed_hosts: Iterable[str],
    *,
    resolver: Callable[[str, int], list[str]] = default_resolver,
) -> PinnedSource:
    """Admit a request or raise `GitSourceError`; never touches the network except DNS."""
    parts = urlsplit(request.repo_url)
    if parts.scheme != "https":
        raise GitSourceError("scheme", "only https repository URLs are allowed")
    if parts.username or parts.password or "@" in parts.netloc:
        raise GitSourceError("userinfo", "credentials must not be embedded in the URL; use credential_ref")
    if parts.query or parts.fragment:
        raise GitSourceError("url", "query strings and fragments are not allowed")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host or not _HOST.fullmatch(host):
        raise GitSourceError("host", "invalid repository host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise GitSourceError("host", "IP literal hosts are not allowed")
    try:
        port = parts.port if parts.port is not None else 443
    except ValueError:
        raise GitSourceError("port", "invalid repository port") from None
    if not port:
        raise GitSourceError("port", "invalid repository port")
    if not host_allowed(host, port, allowed_hosts):
        raise GitSourceError("host-not-allowed", f"{host}:{port} is not in the operator allow-list")
    addresses = resolver(host, port)
    if not addresses:
        raise GitSourceError("dns", "host did not resolve")
    for address in addresses:
        if not _public(address):
            raise GitSourceError("address", f"{host} resolves to a non-public address")
    return PinnedSource(request.repo_url, host, port, addresses[0], request.revision)


def _refuse_escaping_link(path: Path, root: Path, base: Path) -> None:
    target_path = path.parent / os.readlink(path)
    try:
        try:
            target = target_path.resolve(strict=True)
        except FileNotFoundError:
            target = target_path.resolve()
    except RuntimeError:
        raise GitSourceError("symlink", f"{path.relative_to(root)} has a symlink loop") from None
    except OSError as exc:
        if exc.errno != errno.ELOOP:
            raise
        raise GitSourceError("symlink", f"{path.relative_to(root)} has a symlink loop") from None
    if base != target and base not in target.parents:
        raise GitSourceError("symlink", f"{path.relative_to(root)} points outside the checkout")


def check_tree(root: Path, *, max_bytes: int = MAX_BYTES, max_files: int = MAX_FILES) -> tuple[int, int]:
    """Enforce size and file-count caps and refuse symlinks that escape the checkout."""
    total = files = 0
    base = root.resolve()
    for current, dirs, names in os.walk(root, followlinks=False):
        if ".git" in dirs:
            dirs.remove(".git")
        # os.walk lists symlinks to directories under `dirs` and never descends them, so check both.
        for name in dirs:
            path = Path(current, name)
            if path.is_symlink():
                _refuse_escaping_link(path, root, base)
        for name in names:
            path = Path(current, name)
            if path.is_symlink():
                _refuse_escaping_link(path, root, base)
                continue
            files += 1
            total += path.stat().st_size
            if files > max_files or total > max_bytes:
                raise GitSourceError("size", "repository exceeds the file-count or byte limit")
    return total, files


def _git(args: list[str], cwd: Path, env: dict[str, str], runner) -> bytes:
    return runner(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, timeout=FETCH_TIMEOUT).stdout


def _require_dns_pinning(cwd: Path, env: dict[str, str], runner) -> None:
    match = _VERSION.match(_git(["--version"], cwd, env, runner))
    if match is None or tuple(map(int, match.groups())) < (2, 37):
        raise GitSourceError("git-version", "Git 2.37 or newer is required for HTTPS DNS pinning")


def _check_fetched_tree(cwd: Path, env: dict[str, str], cfg: list[str], *, max_bytes: int, max_files: int) -> None:
    """Bound the stream and reject oversized or unsupported snapshots before writing any blob."""
    command = ["git", *cfg, "ls-tree", "-r", "-l", "-z", "FETCH_HEAD"]
    started = monotonic()
    total = files = output_bytes = 0
    pending = b""
    with subprocess.Popen(command, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as git:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(git.stdout, selectors.EVENT_READ)
                while True:
                    remaining = FETCH_TIMEOUT - (monotonic() - started)
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(command, FETCH_TIMEOUT)
                    data = os.read(git.stdout.fileno(), 65536)
                    if not data:
                        break
                    output_bytes += len(data)
                    if output_bytes > _TREE_OUTPUT_LIMIT:
                        raise GitSourceError("size", "repository tree listing exceeds the byte limit")
                    *records, pending = (pending + data).split(b"\0")
                    if len(pending) > _TREE_RECORD_LIMIT:
                        raise GitSourceError("size", "repository tree entry exceeds the byte limit")
                    for record in records:
                        files += 1
                        if files > max_files or len(record) > _TREE_RECORD_LIMIT:
                            raise GitSourceError("size", "repository exceeds the file-count or tree entry limit")
                        header, separator, path = record.partition(b"\t")
                        fields = header.split()
                        if not separator or not path or len(fields) != 4:
                            raise GitSourceError("fetch", "git returned an invalid tree listing")
                        mode, kind, object_id, size = fields
                        if not _TREE_OBJECT_ID.fullmatch(object_id):
                            raise GitSourceError("fetch", "git returned an invalid tree object ID")
                        if mode == b"160000" and kind == b"commit":
                            if size != b"-":
                                raise GitSourceError("fetch", "git returned an invalid submodule entry size")
                            # Count the gitlink as an entry, but never initialize the submodule.
                            continue
                        if mode not in (b"100644", b"100755", b"120000") or kind != b"blob":
                            raise GitSourceError("mode", "repository contains an unsupported tree entry")
                        if not size.isdigit() or len(size) > 20:
                            raise GitSourceError("fetch", "git returned an invalid blob size")
                        total += int(size)
                        if total > max_bytes:
                            raise GitSourceError("size", "repository exceeds the byte limit")
            remaining = FETCH_TIMEOUT - (monotonic() - started)
            if remaining <= 0:
                raise subprocess.TimeoutExpired(command, FETCH_TIMEOUT)
            if git.wait(timeout=remaining) or pending:
                raise GitSourceError("fetch", "git did not return a complete tree listing")
        finally:
            if git.poll() is None:
                git.kill()


def fetch(
    source: PinnedSource,
    dest: Path,
    *,
    runner=subprocess.run,
    allow_schemes: str = "https",
    max_bytes: int = MAX_BYTES,
    max_files: int = MAX_FILES,
    github_user_token: str | None = None,
) -> Path:
    """Fetch exactly `source.revision` with redirects off, connecting to the pinned address.

    `dest` must not exist. The `.git` directory is removed so it never enters the build
    context. Submodules and LFS are never initialised.
    """
    if not _FETCH_SLOTS.acquire(blocking=False):
        raise GitSourceError("busy", "Git fetch capacity is temporarily exhausted")
    try:
        return _fetch(
            source,
            dest,
            runner=runner,
            allow_schemes=allow_schemes,
            max_bytes=max_bytes,
            max_files=max_files,
            github_user_token=github_user_token,
        )
    finally:
        _FETCH_SLOTS.release()


def _fetch(source, dest, *, runner, allow_schemes, max_bytes, max_files, github_user_token):
    if dest.exists():
        raise GitSourceError("dest", "destination already exists")
    dest.mkdir(parents=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(dest.parent),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ALLOW_PROTOCOL": allow_schemes,
        "GIT_LFS_SKIP_SMUDGE": "1",
    }
    fetch_env = env
    url = source.url
    if github_user_token is not None:
        if source.host != "github.com" or source.port != 443 or repository_parts(url) is None:
            raise GitSourceError("credential", "GitHub credentials require the exact canonical repository")
        url += ".git"
        encoded = base64.b64encode(f"x-access-token:{github_user_token}".encode("ascii")).decode("ascii")
        # Scope the header to this HTTPS repository. Do not pass it on argv, set
        # it in the checkout config or make it available to checkout subprocesses.
        fetch_env = {
            **env,
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"http.{url}.extraHeader",
            "GIT_CONFIG_VALUE_0": f"Authorization: Basic {encoded}",
        }
    resolve = f"{source.host}:{source.port}:{source.address}"
    cfg = [
        "-c",
        "http.followRedirects=false",
        "-c",
        f"http.curloptResolve={resolve}",
        "-c",
        "protocol.version=2",
        "-c",
        "submodule.recurse=false",
        "-c",
        "fetch.unpackLimit=1",
    ]
    try:
        _require_dns_pinning(dest, env, runner)
        _git(["init", "-q"], dest, env, runner)
        _git([*cfg, "fetch", "-q", "--depth=1", "--no-tags", url, source.revision], dest, fetch_env, runner)
        head = _git([*cfg, "rev-parse", "FETCH_HEAD^{commit}"], dest, env, runner).strip()
        if head != source.revision.encode("ascii"):
            raise GitSourceError("revision", "fetched commit does not match the pinned revision")
        _check_fetched_tree(dest, env, cfg, max_bytes=max_bytes, max_files=max_files)
        _git(["checkout", "-q", "--detach", "FETCH_HEAD"], dest, env, runner)
        check_tree(dest, max_bytes=max_bytes, max_files=max_files)
    except (subprocess.SubprocessError, OSError) as exc:
        raise GitSourceError("fetch", f"git failed: {type(exc).__name__}") from None
    shutil.rmtree(dest / ".git")
    return dest
