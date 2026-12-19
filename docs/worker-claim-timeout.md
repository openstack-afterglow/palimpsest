# Proposal: log a timed-out poll at INFO only after an exact empty settlement

Local candidate based on `5778947`, not a release or a C8 result. The 0.3.48
handoff (`docs/development-handoff.md`, 2026-12-18) correlates two 30 s stalls
with VIP transitions and reports worker disk pressure. Neither explains all
warnings. We have no production receipt tying a particular warning to an
empty poll, a failed attempt, a SQL lock wait, a network fault or slow fsync.

## What the source proves

Paths below are relative to `hub/src/palimpsest_hub/` unless noted.

- `build_worker.py:343-361,457-495,896-935`: under a local exclusive flock the
  worker fsyncs `claim_pending` (protocol, channel UUID, increasing sequence)
  before one POST. It polls image first, then recipe on 204; 202 must supply an
  exact job/lease UUID pair which is journaled before execution.
- `build_worker.py:140-145,182-241`: a fresh `HTTPSConnection` has a **10 s
  socket timeout** and, on claims, a separate **30 s monotonic deadline**.
  Expiry shuts down the socket and is checked across the response context,
  including local processing. A socket timeout before expiry can surface as
  `TimeoutError`; `BuildTimeout` means the absolute deadline fired/was
  exceeded, not necessarily 10 s waiting for the Hub. `build_worker.py:909-913`
  even clears the journal *inside* the 204 context. Without a usable response,
  the client cannot infer whether the POST was sent, committed, or arrived late.
- `api/builds.py:230-252,261-275` and `api/image_jobs.py:317-329`: both routes
  require the worker key and canonical identity. GET on the same claim route
  is a **state-changing fence**, `no-store`, not a queue probe.
  `services/builds.py:68-75,143-181,207-211` and
  `services/image_jobs.py:836-849,891-935,957-961`: recipe adds a CAS flock;
  both use a deployment-wide SQL mutex **per protocol**, lock active/queued
  rows `FOR UPDATE`, and commit the receipt with selection and lease. The
  mutex is a write lock on a named row, including when there is no queued row;
  neither claim passes a custom wait bound (`services/worker_leases.py:209-226,247-268`).
- `models.py:187` and `services/claim_recovery.py:13-34`: same channel/protocol
  and current sequence replays the committed result, not a new selection or
  deadline. Older sequences get 409. If GET wins the race, it commits empty;
  a delayed POST cannot take a job. If POST wins, GET returns empty or the
  original job/lease. Eligible unclaimed work remains available to a new poll.
- `build_worker.py:635-655,676-707,720-785`: recovery checks the exact binding
  and typed outcome. Empty checkpoints idle; an assignment is **not executed**:
  persist its identity, clean up, fail the exact attempt, verify terminal
  status, then dispose. This is at-most-once execution, **not** guaranteed
  successful delivery. Unavailable/mismatched recovery halts with the journal
  retained; startup settles before polling. An abandoned lease can remain
  `building` until observed expired, then becomes `error/worker_interrupted`,
  not a retry (`services/builds.py:58-65`; `services/image_jobs.py:847-849`).

## Diagnostic decision

At `5778947:hub/src/palimpsest_hub/build_worker.py:933-945` the WARNING **precedes**
settlement. In the proposal (`build_worker.py:757-767,938-966`) only a timeout
before the POST yields a response, followed by an exact empty GET **and** a
successful idle checkpoint, earns `INFO ... settled empty`. Cause, channel,
protocol and sequence remain observable; no exception payload or lease is
logged. A recovered assignment, other transport/protocol failure, timeout
masking a TLS failure, late timeout after a 204, or failed settlement still
warns. Returning normally from `reconcile()` alone is not proof of an empty
receipt. No retries, backoff, wire, lock, timeout or state transitions change.
Lengthening the timeout would delay detection without proving the disposition.

Tests under `hub/tests/`: `test_build_worker.py:1229` onward covers both log
levels, exact headers, sequence advance, restart, assignment and failed GET;
`test_image_executor.py:229` onward checks the image route and no fallback.
`test_builds.py:656-714`, `test_image_jobs.py:892-964` and
`test_build_ownership.py:466-540` exercise replay, GET-before-POST, in-flight
transactions and rollback. These SQLite/worker tests are not the separate
MariaDB/process lane (`test_database_pool.py:1063`).

After independent review and an owner-approved rollout, correlate worker
outcomes with existing Hub request timing and journal progress. Check for
continued polling and count INFO timeouts as latency incidents; do not infer
healthy infrastructure or a passing C8 window from a lower log severity.
