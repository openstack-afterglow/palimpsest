from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone

import pytest

from palimpsest_hub.services.git_context_retention import (
    DEFAULT_STAGED_ARCHIVE_BYTES,
    PROJECT_RETAINED_CONTEXT_BYTES,
    CollectableContextBlob,
    ContextUpload,
    JobContext,
    ReleaseJobContext,
    ReleaseUploadContext,
    RetainedContext,
    fits_project_retention_cap,
    fits_staged_archive,
    plan_context_expiry,
)

NOW = datetime(2026, 11, 30, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=30)
A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64
UPLOAD = ContextUpload("project", "user", A, "upload-1")
EXPIRED = JobContext("old-job", UPLOAD, "complete", CUTOFF)
RELEASE_JOB = ReleaseJobContext(EXPIRED.job_id, UPLOAD)
RELEASE_UPLOAD = ReleaseUploadContext(UPLOAD)
COLLECT = CollectableContextBlob(A)


@pytest.mark.parametrize(
    ("size_bytes", "allowed"), [(0, False), (16 * 2**20 - 1, True), (16 * 2**20, True), (16 * 2**20 + 1, False)]
)
def test_staged_archive_default_uses_mib(size_bytes, allowed):
    assert DEFAULT_STAGED_ARCHIVE_BYTES == 16 * 2**20
    assert fits_staged_archive(size_bytes) is allowed


def test_staged_archive_limit_can_be_overridden():
    assert fits_staged_archive(17 * 2**20, max_bytes=17 * 2**20)


@pytest.mark.parametrize("offset", [-1, 0, 1])
def test_aggregate_cap_counts_binary_gib_and_includes_exact_limit(offset):
    assert PROJECT_RETAINED_CONTEXT_BYTES == 10 * 2**30
    candidate = RetainedContext("project", A, 16 * 2**20)
    retained = [RetainedContext("project", B, 10 * 2**30 - candidate.size_bytes + offset)]
    assert fits_project_retention_cap(candidate, retained) is (offset <= 0)


def test_retained_digests_count_once_within_project_only():
    candidate = RetainedContext("project", A, 1)
    full = RetainedContext("project", B, 10 * 2**30 - 1)
    outside_project = RetainedContext("Project", A, 10 * 2**30)
    assert fits_project_retention_cap(candidate, [full, full, candidate, outside_project])
    assert not fits_project_retention_cap(replace(candidate, digest="sha256:" + "c" * 64), [full, candidate])


@pytest.mark.parametrize("size_bytes", [-1, 0, 2])
def test_invalid_or_conflicting_size_cannot_reduce_accounted_bytes(size_bytes):
    candidate = RetainedContext("project", A, 1)
    assert not fits_project_retention_cap(candidate, [replace(candidate, size_bytes=size_bytes)])


def plan(*jobs, uploads=(UPLOAD,), other_references=(), clock=lambda: NOW):
    return plan_context_expiry(uploads=uploads, jobs=jobs, other_referenced_digests=other_references, clock=clock)


@pytest.mark.parametrize(
    ("status", "completed_at", "expired"),
    [
        ("complete", CUTOFF + timedelta(microseconds=1), False),
        ("complete", CUTOFF, True),
        ("complete", CUTOFF - timedelta(microseconds=1), True),
        ("error", CUTOFF, True),
        ("error", None, False),
        ("complete", CUTOFF.replace(tzinfo=None), False),
        ("building", CUTOFF, False),
        ("queued", None, False),
        ("unknown", CUTOFF, False),
    ],
)
def test_only_completed_terminal_jobs_expire_at_30_elapsed_days(status, completed_at, expired):
    assert plan(replace(EXPIRED, status=status, completed_at=completed_at)) == (
        (RELEASE_JOB, RELEASE_UPLOAD, COLLECT) if expired else ()
    )


def test_expiry_compares_absolute_time_and_reads_clock_once():
    moments = iter([NOW])
    completed = CUTOFF.astimezone(timezone(timedelta(hours=9)))
    assert plan(replace(EXPIRED, completed_at=completed), clock=lambda: next(moments)) == (
        RELEASE_JOB,
        RELEASE_UPLOAD,
        COLLECT,
    )


def test_naive_clock_cannot_produce_expiry_actions():
    with pytest.raises(ValueError, match="timezone-aware"):
        plan(EXPIRED, clock=lambda: NOW.replace(tzinfo=None))


@pytest.mark.parametrize(
    "protected",
    [
        JobContext("queued-job", UPLOAD, "queued"),
        JobContext("active-job", UPLOAD, "building"),
        JobContext("new-job", UPLOAD, "complete", CUTOFF + timedelta(microseconds=1)),
        JobContext("missing-completion", UPLOAD, "error"),
        JobContext("non-git-job", UPLOAD, "complete", CUTOFF, retention_applies=False),
    ],
)
def test_shared_upload_remains_until_last_job_expires(protected):
    assert plan(EXPIRED, protected) == (RELEASE_JOB,)


def test_each_job_releases_before_shared_upload_and_single_cas_candidate():
    another = replace(EXPIRED, job_id="a-job", status="error")
    assert plan(EXPIRED, another) == (ReleaseJobContext("a-job", UPLOAD), RELEASE_JOB, RELEASE_UPLOAD, COLLECT)


@pytest.mark.parametrize("other_upload", [replace(UPLOAD, user_id="other"), replace(UPLOAD, project_id="other")])
def test_same_digest_does_not_release_other_upload_ownership_or_cas(other_upload):
    other_job = JobContext("another-job", other_upload, "building")
    assert plan(EXPIRED, other_job, uploads=[UPLOAD, other_upload]) == (RELEASE_JOB, RELEASE_UPLOAD)
    assert plan(EXPIRED, other_job, uploads=[UPLOAD]) == (RELEASE_JOB, RELEASE_UPLOAD)
    assert plan(EXPIRED, uploads=[UPLOAD, other_upload]) == (RELEASE_JOB, RELEASE_UPLOAD)


def test_non_context_durable_references_protect_shared_bytes():
    assert plan(EXPIRED, other_references=[A, A, B]) == (RELEASE_JOB, RELEASE_UPLOAD)
    assert plan(EXPIRED, other_references=[B]) == (RELEASE_JOB, RELEASE_UPLOAD, COLLECT)


def test_unclaimed_upload_does_not_expire_without_a_terminal_job():
    assert plan() == ()


def test_plan_can_resume_after_job_and_upload_references_are_released():
    job_ref_released = replace(EXPIRED, has_reference=False)
    assert plan(job_ref_released) == (RELEASE_UPLOAD, COLLECT)
    assert plan(job_ref_released, uploads=[]) == (COLLECT,)
    assert plan(job_ref_released, uploads=[], other_references=[A]) == ()


def test_expired_job_does_not_release_a_reregistered_upload():
    reregistered = replace(UPLOAD, upload_id="upload-2")
    assert plan(replace(EXPIRED, has_reference=False), uploads=[reregistered]) == ()


def test_action_order_is_independent_of_input_order():
    second_upload = ContextUpload("another-project", "user", B, "upload-3")
    second_job = JobContext("z-job", second_upload, "error", CUTOFF)
    expected = (
        RELEASE_JOB,
        ReleaseJobContext(second_job.job_id, second_upload),
        ReleaseUploadContext(second_upload),
        RELEASE_UPLOAD,
        COLLECT,
        CollectableContextBlob(B),
    )
    assert plan(second_job, EXPIRED, uploads=[UPLOAD, second_upload]) == expected
    assert plan(EXPIRED, second_job, uploads=[second_upload, UPLOAD]) == expected
