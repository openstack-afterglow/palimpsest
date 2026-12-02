"""Plan M54 Git context quota decisions and reference expiry without storage effects."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

PROJECT_RETAINED_CONTEXT_BYTES = 10 * 2**30  # GiB, matching image_quota.GIB
DEFAULT_STAGED_ARCHIVE_BYTES = 16 * 2**20
CONTEXT_RETENTION = timedelta(days=30)
_TERMINAL_STATUSES = frozenset({"complete", "error"})


@dataclass(frozen=True, slots=True)
class RetainedContext:
    project_id: str
    digest: str
    size_bytes: int


def fits_staged_archive(size_bytes: int, *, max_bytes: int = DEFAULT_STAGED_ARCHIVE_BYTES) -> bool:
    return 0 < size_bytes <= max_bytes


def fits_project_retention_cap(candidate: RetainedContext, retained: Iterable[RetainedContext]) -> bool:
    """Count distinct retained digests in the candidate's project, including this archive.

    Supply all archives with live upload or job references, even if eligible for expiry.
    Quota is freed by releasing references, not by planning their release.
    """
    if not 0 < candidate.size_bytes <= PROJECT_RETAINED_CONTEXT_BYTES:
        return False
    sizes = {candidate.digest: candidate.size_bytes}
    total = candidate.size_bytes
    for context in retained:
        if context.project_id != candidate.project_id:
            continue
        if not 0 < context.size_bytes <= PROJECT_RETAINED_CONTEXT_BYTES:
            return False
        known_size = sizes.get(context.digest)
        if known_size is not None:
            if context.size_bytes != known_size:
                return False
            continue
        sizes[context.digest] = context.size_bytes
        total += context.size_bytes
        if total > PROJECT_RETAINED_CONTEXT_BYTES:
            return False
    return True


@dataclass(frozen=True, order=True, slots=True)
class ContextUpload:
    """One owned registration; use a new upload ID when registering a released context again."""

    project_id: str
    user_id: str
    digest: str
    upload_id: str


@dataclass(frozen=True, slots=True)
class JobContext:
    job_id: str
    upload: ContextUpload
    status: str
    completed_at: datetime | None = None
    has_reference: bool = True
    retention_applies: bool = True


@dataclass(frozen=True, order=True, slots=True)
class ReleaseJobContext:
    job_id: str
    upload: ContextUpload


@dataclass(frozen=True, slots=True)
class ReleaseUploadContext:
    upload: ContextUpload


@dataclass(frozen=True, slots=True)
class CollectableContextBlob:
    digest: str


type RetentionAction = ReleaseJobContext | ReleaseUploadContext | CollectableContextBlob


def _expired(job: JobContext, now: datetime) -> bool:
    completed = job.completed_at
    return (
        job.retention_applies
        and job.status in _TERMINAL_STATUSES
        and completed is not None
        and completed.utcoffset() is not None
        and now - completed.astimezone(UTC) >= CONTEXT_RETENTION
    )


def plan_context_expiry(
    *,
    uploads: Iterable[ContextUpload],
    jobs: Iterable[JobContext],
    other_referenced_digests: Iterable[str],
    clock: Callable[[], datetime],
) -> tuple[RetentionAction, ...]:
    """Return releases in job, upload, then CAS order from a consistent reference snapshot.

    Supply managed uploads and all their job dependencies, including protected non-Git
    jobs (retention_applies=False) and expired jobs whose refs were already released.
    Also supply all other durable references by digest, including outside this project
    or policy. Recheck reference state under the storage locks before applying actions.
    Uploads with no expiry evidence and unrelated CAS orphans are not swept here.
    """
    now = clock()
    if now.utcoffset() is None:
        raise ValueError("retention clock must return a timezone-aware datetime")
    now = now.astimezone(UTC)

    expired_uploads: set[ContextUpload] = set()
    needed_uploads: set[ContextUpload] = set()
    job_releases: set[ReleaseJobContext] = set()
    for job in jobs:
        if _expired(job, now):
            expired_uploads.add(job.upload)
            if job.has_reference:
                job_releases.add(ReleaseJobContext(job.job_id, job.upload))
        else:
            needed_uploads.add(job.upload)

    retained_uploads = set(uploads)
    upload_releases = (retained_uploads & expired_uploads) - needed_uploads
    retained_digests = set(other_referenced_digests)
    retained_digests.update(upload.digest for upload in needed_uploads)
    retained_digests.update(upload.digest for upload in retained_uploads - upload_releases)
    collectible = {upload.digest for upload in expired_uploads} - retained_digests

    return (
        *sorted(job_releases),
        *(ReleaseUploadContext(upload) for upload in sorted(upload_releases)),
        *(CollectableContextBlob(digest) for digest in sorted(collectible)),
    )
