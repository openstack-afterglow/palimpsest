"""Stage a pinned Git revision as a content-addressed build-context blob.

Order of effects, each gated by the previous one:
1. an empty operator allow-list refuses before any DNS or network work (`GitStagingUnavailable`);
2. any caller-supplied `credential_ref` is refused; only linked admission can
   pass a verified user's credential separately;
3. `git_source.validate` admits the request (https, allow-listed host, every resolved address
   public) and pins the first address;
4. `git_source.fetch` checks out exactly the pinned commit into a scratch directory under the
   store root, with redirects off and the address pinned, then bounds the tree;
5. the build context is `context_subdir` of the checkout: it must be a real directory inside the
   checkout, and `dockerfile_path` must be a regular file in the checkout (sent
   inline to the worker); the context's own `.dockerignore` applies;
6. inspect the deterministic tar under `max_context_bytes` before the caller
   publishes it under its CAS lock;
7. the scratch directory is removed on every path, success or failure.

The admission path owns durable reference registration. Anonymous Git admission
passes its registration callback to keep publication and registration under one lock.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from palimpsest_hub.services import devcontainer, git_source
from palimpsest_hub.services.git_context import ContextError, ContextTooLarge, parse_ignore, write_context_tar
from palimpsest_hub.services.git_source import GitBuildRequest, GitSourceError, default_resolver
from palimpsest_hub.services.hub_store import FinalizedBlob, LocalPathBlobStore
from palimpsest_hub.services.worker_leases import run_blocking

STALE_SCRATCH_SECONDS = 3600.0
# Defaults mirror the Hub settings palimpsest_hub_max_context_members / _expanded_bytes.
DEFAULT_MAX_MEMBERS = 10000
DEFAULT_MAX_EXPANDED_BYTES = 256 * 1024**2


class GitStagingUnavailable(RuntimeError):
    """No hosts are allow-listed, so Git staging is switched off and nothing is contacted."""


@dataclass(frozen=True, slots=True)
class StagedGitContext:
    blob_digest: str
    size_bytes: int
    entries: int
    revision: str
    host: str
    dockerfile_text: str  # the Dockerfile body, sent inline to the image job
    devcontainer: dict | None = field(default=None, repr=False)
    plan: devcontainer.Plan | None = None


@dataclass(frozen=True, slots=True)
class PreparedGitContext:
    source: Path
    verified: FinalizedBlob
    context: StagedGitContext


def sweep_stale_scratch(uploads_dir: Path, *, now: float, max_age: float = STALE_SCRATCH_SECONDS) -> int:
    """Remove `gitctx-*` scratch trees left by a process that died mid-stage.

    A live stage keeps its directory's mtime fresh by writing into it, so an hour without
    activity means no live stage owns it. Anything else under `uploads/` is left alone.
    """
    if not uploads_dir.is_dir():
        return 0
    removed = 0
    for entry in uploads_dir.iterdir():
        if not entry.name.startswith("gitctx-") or entry.is_symlink() or not entry.is_dir():
            continue
        if now - entry.stat().st_mtime > max_age:
            shutil.rmtree(entry, ignore_errors=True)
            removed += 1
    return removed


def _real_dir_inside(checkout: Path, rel: str) -> Path:
    path = checkout / rel
    if path.is_symlink() or not path.is_dir():
        raise GitSourceError("context", "context_subdir must be a real directory in the checkout")
    if not path.resolve(strict=True).is_relative_to(checkout.resolve(strict=True)):
        raise GitSourceError("context", "context_subdir escapes the checkout")
    return path


def _check_dockerfile(checkout: Path, dockerfile_path: str) -> None:
    # The worker writes the admitted Dockerfile text itself and never reads one from the context,
    # so the file only has to exist in the checkout to be read.
    path = checkout / dockerfile_path
    if path.is_symlink() or not path.is_file():
        raise GitSourceError("dockerfile", "dockerfile_path must be a regular file in the checkout")
    # A symlinked parent directory can point outside the checkout; check the resolved location.
    if not path.resolve(strict=True).is_relative_to(checkout.resolve(strict=True)):
        raise GitSourceError("dockerfile", "dockerfile_path resolves outside the checkout")


MAX_DOCKERIGNORE_BYTES = 64 * 1024


def _read_dockerignore(context: Path) -> list[str]:
    path = context / ".dockerignore"
    if not path.is_file() or path.is_symlink():
        return []
    # The file comes from the repository; its rules are evaluated for every entry of the context.
    if path.stat().st_size > MAX_DOCKERIGNORE_BYTES:
        raise ContextError(".dockerignore exceeds the byte limit")
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except UnicodeDecodeError:
        raise ContextError(".dockerignore is not valid UTF-8") from None


MAX_DOCKERFILE_BYTES = 1024 * 1024


def _read_dockerfile(checkout: Path, dockerfile_path: str) -> str:
    path = checkout / dockerfile_path
    if path.stat().st_size > MAX_DOCKERFILE_BYTES:
        raise GitSourceError("dockerfile", "Dockerfile exceeds the byte limit")
    try:
        return path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise GitSourceError("dockerfile", "Dockerfile is not valid UTF-8") from None


def _pack(
    context: Path, out: Path, max_members: int, max_expanded_bytes: int, *, ignore=None, exclude=None
) -> tuple[str, int]:
    too_large = GitSourceError("context", "build context exceeds the worker's member or byte limit")
    if ignore is None:
        ignore = _read_dockerignore(context)
    try:
        with out.open("wb") as handle:
            # Stop at the first entry beyond the member limit instead of packing all of them first.
            digest, entries = write_context_tar(
                context, handle, ignore_lines=ignore, max_entries=max_members, exclude=exclude
            )
    except ContextTooLarge:
        raise too_large from None
    # Mirror the worker's extract_context limits so an oversized repo fails here, not in the worker.
    with tarfile.open(out) as tar:
        members = tar.getmembers()
    expanded = sum(member.size for member in members)
    if len(members) > max_members or expanded > max_expanded_bytes:
        raise too_large
    return digest, entries


def _dev_error(code, message, path=None, *, status=422):
    return devcontainer.DevcontainerError([devcontainer.Diagnostic(code, "", message)], path=path, status=status)


def _snapshot_path(checkout, relative, *, directory=False, optional=False, selected=None):
    """No symlink components in a worker-owned checkout, before any reads."""
    path = checkout
    parts = relative.split("/") if relative != "." else []
    for index, part in enumerate(parts):
        spelling_mismatch = False
        for entry in path.iterdir():
            if entry.name == part:
                break
            spelling_mismatch |= entry.name.casefold() == part.casefold()
        else:
            if spelling_mismatch:
                raise _dev_error("devcontainer_invalid", "Snapshot path does not match exact checkout case", selected)
            if optional:
                return None
            raise _dev_error("devcontainer_missing", "Required snapshot path is missing", selected)
        path /= part
        mode = path.lstat().st_mode
        predicate = stat.S_ISDIR if index < len(parts) - 1 or directory else stat.S_ISREG
        if not predicate(mode):
            raise _dev_error("devcontainer_invalid", "Snapshot path is not a real file or directory", selected)
    return path


def _discover(checkout, selector):
    if selector is not None:
        return selector, _snapshot_path(checkout, selector, selected=selector)
    for selector in devcontainer.PRIMARY_CONFIG:
        match = _snapshot_path(checkout, selector, optional=True, selected=selector)
        if match is not None:
            return selector, match
    parent = _snapshot_path(checkout, ".devcontainer", directory=True, optional=True)
    candidates = []
    if parent is not None:
        for entry in parent.iterdir():
            path = f".devcontainer/{entry.name}/devcontainer.json"
            if not devcontainer.config_path(path):
                continue
            if entry.is_symlink():
                raise _dev_error("devcontainer_invalid", "Config discovery may not traverse a symlink")
            if not entry.is_dir():
                continue
            match = _snapshot_path(entry, "devcontainer.json", optional=True, selected=path)
            if match is not None:
                candidates.append((path, match))
                if len(candidates) > 1:
                    raise _dev_error("devcontainer_ambiguous", "Select one exact devcontainer config path")
    if not candidates:
        raise _dev_error("devcontainer_missing", "No devcontainer config found")
    return candidates[0]


def _bounded_read(checkout, path, limit, selected):
    parts = path.relative_to(checkout).parts
    directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        parent = os.open(checkout, directory_flags)
        try:
            for name in parts[:-1]:
                child = os.open(name, directory_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise _dev_error("devcontainer_invalid", "Snapshot input is not a regular file", selected)
            data = stream.read(limit + 1)
    except OSError:
        raise _dev_error("devcontainer_invalid", "Cannot read the exact regular snapshot input", selected) from None
    if len(data) > limit:
        raise _dev_error("devcontainer_limit", "Snapshot file exceeds its byte limit", selected, status=413)
    return data


def _prepare_devcontainer(
    checkout, selector, out, max_members, max_expanded_bytes, policy_version=devcontainer.POLICY_VERSION
):
    selected, config = _discover(checkout, selector)
    raw = _bounded_read(checkout, config, devcontainer.MAX_CONFIG_BYTES, selected)
    plan = devcontainer.convert(raw, selected, policy_version)
    if devcontainer.config_layout(plan.build.dockerfile):
        raise _dev_error("devcontainer_invalid", "A devcontainer config cannot be used as Dockerfile input", selected)
    context = _snapshot_path(checkout, plan.build.context, directory=True, selected=selected)
    dockerfile = _snapshot_path(checkout, plan.build.dockerfile, selected=selected)
    body = _bounded_read(checkout, dockerfile, MAX_DOCKERFILE_BYTES, selected)
    try:
        text = body.decode("utf-8")
    except UnicodeDecodeError:
        raise _dev_error("devcontainer_invalid", "Dockerfile is not valid UTF-8", selected) from None
    if not text:
        raise _dev_error("devcontainer_invalid", "Dockerfile is empty", selected)
    prefix = "" if plan.build.context == "." else plan.build.context + "/"
    specific = plan.build.dockerfile + ".dockerignore"
    primary = _snapshot_path(checkout, specific, optional=True, selected=selected)
    if primary is None:
        primary = _snapshot_path(checkout, prefix + ".dockerignore", optional=True, selected=selected)
    plm = _snapshot_path(checkout, prefix + ".plmignore", optional=True, selected=selected)
    sources = []
    rules = []
    remaining = MAX_DOCKERIGNORE_BYTES
    try:
        for path in (primary, plm):
            if path is not None:
                content = _bounded_read(checkout, path, remaining, selected)
                remaining -= len(content)
                sources.append(path.relative_to(checkout).as_posix())
                rules.extend(content.decode("utf-8").splitlines())
        effective = parse_ignore(rules)
    except (UnicodeDecodeError, ContextError):
        raise _dev_error("devcontainer_invalid", "Invalid context ignore rules", selected) from None

    def exclude(relative):
        return (
            ".git" in relative.split("/")
            or devcontainer.config_layout(prefix + relative)
            # The Hub has already applied the exact ignore selection; do not
            # let the worker's Dockerfile frontend read a different root rule set.
            or relative == ".dockerignore"
        )

    digest, entries = _pack(context, out, max_members, max_expanded_bytes, ignore=rules, exclude=exclude)
    profile = plan.dev.to_dict()
    provenance = {
        "version": plan.version,
        "selected_path": selected,
        "config_digest": "sha256:" + hashlib.sha256(raw).hexdigest(),
        "dockerfile_path": plan.build.dockerfile,
        "dockerfile_digest": "sha256:" + hashlib.sha256(body).hexdigest(),
        "context_path": plan.build.context,
        "context_digest": "sha256:" + digest,
        "ignore_digest": devcontainer.digest_json({"sources": sources, "rules": effective, "version": plan.version}),
        "profile": profile,
        "profile_digest": devcontainer.profile_digest(plan.version, profile),
        "plan_digest": plan.digest,
        "notices": [asdict(item) for item in plan.notices],
    }
    return text, digest, entries, provenance, plan


@asynccontextmanager
async def prepare_git_context(
    request: GitBuildRequest,
    *,
    allowed_hosts: Iterable[str],
    store: LocalPathBlobStore,
    max_context_bytes: int,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    resolver: Callable[[str, int], list[str]] = default_resolver,
    runner=None,
    github_user_token: str | None = None,
    import_devcontainer: bool = False,
    config_selector: str | None = None,
    policy_version: int = devcontainer.POLICY_VERSION,
):
    hosts = tuple(allowed_hosts)
    if not hosts:
        raise GitStagingUnavailable("git staging has no allow-listed hosts")
    if request.credential_ref is not None:
        raise GitSourceError("credential", "caller-supplied credential_ref is not accepted")
    run = subprocess.run if runner is None else runner  # looked up at call time, not import time
    pinned = await run_blocking(git_source.validate, request, hosts, resolver=resolver)
    await run_blocking(lambda: store.uploads_dir.mkdir(parents=True, exist_ok=True))
    await run_blocking(sweep_stale_scratch, store.uploads_dir, now=time.time())
    scratch = Path(await run_blocking(tempfile.mkdtemp, prefix="gitctx-", dir=store.uploads_dir))
    try:
        checkout = scratch / "src"
        kwargs = {"github_user_token": github_user_token} if github_user_token is not None else {}
        await run_blocking(git_source.fetch, pinned, checkout, runner=run, **kwargs)
        profile = plan = None
        tar_path = scratch / "context.tar"
        if import_devcontainer:
            dockerfile_text, digest, entries, profile, plan = await run_blocking(
                _prepare_devcontainer,
                checkout,
                config_selector,
                tar_path,
                max_members,
                max_expanded_bytes,
                policy_version,
            )
        else:
            context = await run_blocking(_real_dir_inside, checkout, request.context_subdir)
            await run_blocking(_check_dockerfile, checkout, request.dockerfile_path)
            dockerfile_text = await run_blocking(_read_dockerfile, checkout, request.dockerfile_path)
            digest, entries = await run_blocking(_pack, context, tar_path, max_members, max_expanded_bytes)
        finalized = await run_blocking(store.inspect_file, tar_path, max_bytes=max_context_bytes)
        if finalized.blob_digest != f"sha256:{digest}":
            raise GitSourceError("digest", "staged blob digest does not match the packed context")
        context = StagedGitContext(
            blob_digest=finalized.blob_digest,
            size_bytes=finalized.size_bytes,
            entries=entries,
            revision=pinned.revision,
            host=pinned.host,
            dockerfile_text=dockerfile_text,
            devcontainer=profile,
            plan=plan,
        )
        yield PreparedGitContext(tar_path, finalized, context)
    finally:
        await run_blocking(shutil.rmtree, scratch, True)


async def stage_git_context(
    request: GitBuildRequest,
    *,
    allowed_hosts: Iterable[str],
    store: LocalPathBlobStore,
    max_context_bytes: int,
    max_members: int = DEFAULT_MAX_MEMBERS,
    max_expanded_bytes: int = DEFAULT_MAX_EXPANDED_BYTES,
    resolver: Callable[[str, int], list[str]] = default_resolver,
    runner=None,
    register: Callable[[StagedGitContext, bool], Awaitable[None]] | None = None,
) -> StagedGitContext:
    from palimpsest_hub.api.hub import _locked_blob

    async with (
        prepare_git_context(
            request,
            allowed_hosts=allowed_hosts,
            store=store,
            max_context_bytes=max_context_bytes,
            max_members=max_members,
            max_expanded_bytes=max_expanded_bytes,
            resolver=resolver,
            runner=runner,
        ) as prepared,
        _locked_blob(store, prepared.context.blob_digest),
    ):
        created = await run_blocking(store.publish_verified, prepared.source, prepared.verified)
        if register is not None:
            await register(prepared.context, created)
        return prepared.context
