"""Expire managed Git context references under the shared CAS digest lock."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import and_, or_, select

from palimpsest_hub.api.hub import _locked_blob
from palimpsest_hub.database import get_session_factory
from palimpsest_hub.git_models import GitContext
from palimpsest_hub.image_models import PalimpsestHubImageJob
from palimpsest_hub.models import RuntimeBlobReference
from palimpsest_hub.services.blob_references import blob_referenced
from palimpsest_hub.services.git_context_retention import (
    CONTEXT_RETENTION,
    CollectableContextBlob,
    ContextUpload,
    JobContext,
    ReleaseJobContext,
    ReleaseUploadContext,
    plan_context_expiry,
)
from palimpsest_hub.services.hub_store import get_blob_store
from palimpsest_hub.services.worker_leases import MutexBusy, role_lease, run_blocking

_JOB, _UPLOAD = "image-job", "git-context"


async def expire_digest(factory, store, digest: str, now: datetime) -> None:
    async with _locked_blob(store, digest), factory() as session:
        pairs = (
            await session.execute(
                select(GitContext, PalimpsestHubImageJob)
                .outerjoin(PalimpsestHubImageJob, PalimpsestHubImageJob.id == GitContext.id)
                .where(GitContext.digest == digest)
            )
        ).all()
        refs = {
            (ref.resource_kind, ref.resource_id): ref
            for ref in await session.scalars(select(RuntimeBlobReference).where(RuntimeBlobReference.digest == digest))
        }
        uploads, jobs, rows = [], [], {}
        for context, job in pairs:
            git = job.request_json.get("git") if job is not None else None
            if (
                job is None
                or job.project_id != context.project_id
                or job.created_by != context.created_by
                or job.context_digest != context.digest
                or not isinstance(git, dict)
                or ("repository_id" not in git and "devcontainer" not in job.request_json)
            ):
                # No valid ownership proof for this digest. Preserve it and its references.
                return
            upload = ContextUpload(context.project_id, context.created_by, digest, context.id)
            completed = job.completed_at
            if completed is not None and completed.tzinfo is None:
                completed = completed.replace(tzinfo=UTC)
            if context.released_at is None:
                uploads.append(upload)
            jobs.append(JobContext(job.id, upload, job.status, completed, (_JOB, job.id) in refs))
            rows[context.id] = context
        # Inspect non-managed references under the same lock after committing releases.
        actions = plan_context_expiry(uploads=uploads, jobs=jobs, other_referenced_digests=(), clock=lambda: now)
        collect = False
        for action in actions:
            if isinstance(action, ReleaseJobContext):
                await session.delete(refs[_JOB, action.job_id])
            elif isinstance(action, ReleaseUploadContext):
                context = rows[action.upload.upload_id]
                ref = refs.get((_UPLOAD, context.id))
                if ref is not None:
                    await session.delete(ref)
                context.released_at = now
            elif isinstance(action, CollectableContextBlob):
                collect = True
        await session.commit()
        released = [row for row in rows.values() if row.released_at is not None]
        if not released:
            return
        if collect and not await blob_referenced(session, digest):
            # Ref releases committed first. A crash or error here leaves a retry ticket.
            await run_blocking(store.delete, digest)
        elif len(released) == len(rows):
            # Keep one retry ticket while non-managed consumers retain the digest.
            released.pop()
        for row in released:
            await session.delete(row)
        await session.commit()


async def run_git_context_expiry(*, factory=None, store=None, now: datetime | None = None) -> None:
    factory = factory or get_session_factory()
    if factory is None:
        raise RuntimeError("Git context expiry requires a database")
    store = store or get_blob_store()
    async with role_lease(factory, "git-context-expiry") as lease:
        if lease is not None:
            await _expire_ready(factory, store, now or datetime.now(UTC), lease)


async def _expire_ready(factory, store, now: datetime, lease) -> None:
    cutoff = now - CONTEXT_RETENTION
    after = ""
    failure = None
    while True:
        async with factory() as session:
            digests = (
                await session.scalars(
                    select(GitContext.digest)
                    .outerjoin(PalimpsestHubImageJob, PalimpsestHubImageJob.id == GitContext.id)
                    .where(
                        GitContext.digest > after,
                        or_(
                            GitContext.released_at.is_not(None),
                            and_(
                                PalimpsestHubImageJob.status.in_(("complete", "error")),
                                PalimpsestHubImageJob.completed_at <= cutoff,
                            ),
                        ),
                    )
                    .order_by(GitContext.digest)
                    .distinct()
                    .limit(64)
                )
            ).all()
        if not digests:
            break
        for digest in digests:
            lease.ensure_owned()
            try:
                await expire_digest(factory, store, digest, now)
            except (OSError, MutexBusy) as exc:
                # This digest remains retryable; do not starve other digests.
                if failure is None:
                    failure = exc
        after = digests[-1]
    if failure is not None:
        raise failure
