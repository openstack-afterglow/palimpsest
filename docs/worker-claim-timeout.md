# Proposal: log a timed-out poll at INFO only after an exact empty settlement

Local candidate based on `5778947`, not a release or a C8 result. The 0.3.48
handoff (`docs/development-handoff.md`, 2026-12-18) correlates two 30 s stalls
with VIP transitions and reports worker disk pressure. Neither explains all
warnings. We have no production receipt tying a particular warning to an
empty poll, a failed attempt, a SQL lock wait, a network fault or slow fsync.

## What the source proves

Paths below are relative to `hub/src/palimpsest_hub/` unless noted.

- `build_worker.py` (`Journal.begin_claim` and `BuildWorker.process_one`): under a local exclusive flock the
  worker fsyncs `claim_pending` (protocol, channel UUID, increasing sequence)
  before one POST. It polls image first, then recipe on 204; 202 must supply an
  exact job/lease UUID pair which is journaled before execution.
- `build_worker.py` (`HttpsTransport.request`): a fresh `HTTPSConnection` has a **10 s
  socket timeout** and, on claims, a separate **30 s monotonic deadline**.
  Expiry shuts down the socket and is checked across the response context,
  including local processing. A socket timeout before expiry can surface as
  `TimeoutError`; `BuildTimeout` means the absolute deadline fired/was
  exceeded, not necessarily 10 s waiting for the Hub. `process_one`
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
- `build_worker.py` (`_recover_claim` and `reconcile`): recovery checks the exact binding
  and typed outcome. Empty checkpoints idle; an assignment is **not executed**:
  persist its identity, clean up, fail the exact attempt, verify terminal
  status, then dispose. This is at-most-once execution, **not** guaranteed
  successful delivery. Unavailable/mismatched recovery halts with the journal
  retained; startup settles before polling. An abandoned lease can remain
  `building` until observed expired, then becomes `error/worker_interrupted`,
  not a retry (`services/builds.py:58-65`; `services/image_jobs.py:847-849`).

## Diagnostic decision

At `5778947` every uncertain POST logged WARNING before settlement. Now only
plausible pre-response timeouts defer their diagnostic. They earn `INFO ...
settled empty` only after a GET for the same claim returns empty **and** the
idle checkpoint succeeds. A recovered assignment or failed recovery still
warns. All other failures log `WARNING ... uncertain` **before** recovery, so
a process exit during disposition cannot erase the diagnostic. If the worker
saw 202 and subsequently verifies an empty receipt, it also logs `WARNING ...
contradicted`: both claim services commit the assignment before returning it.
No retries, wire, timeout or state transitions change.

**Loopback TLS evidence (macOS, CPython 3.12.13, OpenSSL 3.5.6).** The server
read the POST and sent no response. With a 1 s absolute deadline (shorter than
the 10 s idle timeout), the watchdog shut down the socket. `HttpsTransport`
raised `BuildTimeout` from `BrokenPipeError` (EPIPE); even after an exact empty
GET this was WARNING. Unlike `http.client.RemoteDisconnected` from EOF while
reading the HTTP status line, EPIPE does not identify a read: the same deadline
wrapper covers `connection.request()`, which writes using `sendall()`. An empty
receipt cannot rule out a failed write. Do not add `BrokenPipeError` or generic
`OSError` to the INFO causes. These observations do not identify a production
stall. Only the fixed outer error category is logged, not the exception payload.

Tests under `hub/tests/`: `test_build_worker.py` covers the loopback POST/GET,
wrapped non-timeout causes, warning order, contradiction, exact headers,
sequence advance, restart, assignment and failed GET;
`test_image_executor.py:229` onward checks the image route and no fallback.
`test_builds.py:656-714`, `test_image_jobs.py:892-964` and
`test_build_ownership.py:466-540` exercise replay, GET-before-POST, in-flight
transactions and rollback. These SQLite/worker tests are not the separate
MariaDB/process lane (`test_database_pool.py:1063`).

After independent review and an owner-approved rollout, correlate worker
outcomes with existing Hub request timing and journal progress. Check for
continued polling and count INFO timeouts as latency incidents; do not infer
healthy infrastructure or a passing C8 window from a lower log severity.
