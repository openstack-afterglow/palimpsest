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
  a completed client write does not prove when (or whether) the Hub received or committed the POST.
- `api/builds.py:228-252,261-275` and `api/image_jobs.py:317-329`: both routes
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

The transport records two facts **per request**, under the same lock: whether
`HTTPSConnection.request()` finished sending headers and body and the client
entered `getresponse()` before expiry; and whether the deadline successfully
shut down that socket during that wait. Only failure leaving that wait with
both facts raises `ResponseWaitDeadline` (a `BuildTimeout`, still logged as
`cause=BuildTimeout`). The marker is carried by the exception, not shared by
the recovery GET or persisted in the journal. Neither elapsed time alone nor
an OS exception class is evidence of a watchdog interruption. In particular,
a 10 s socket idle timeout without watchdog shutdown is a WARNING.

Only that marked claim failure defers the diagnostic. `INFO ... settled empty`
requires `reconcile()` to return the exact pending identity after validating
the GET's protocol/channel/sequence and durably checkpointing idle. Recovery
failure or a recovered assignment still warns. Other failures log `WARNING ...
uncertain` **before** recovery. If the worker saw 202 and later verifies an
empty receipt it also warns `contradicted`. No retries, wire, timeout, lease or
journal transitions change. This classifies local evidence, not the cause of a
production stall or the health of a C8 window.

Tests under `hub/tests/`: `test_build_worker.py` covers three real TLS POST/GET cases,
late write completion, failed watchdog shutdown, unmarked timeouts, warning order, contradiction, exact headers,
sequence advance, restart, assignment and failed GET;
`test_image_executor.py:229` onward checks the image route and no fallback.
`test_builds.py:656-714`, `test_image_jobs.py:892-964` and
`test_build_ownership.py:466-540` exercise replay, GET-before-POST, in-flight
transactions and rollback. These SQLite/worker tests are not the separate
MariaDB/process lane (`test_database_pool.py:1063`).

## Local verification at `32768e7` (2026-12-19)

Each loopback test used a fresh TLS POST, then one GET returning the exact
empty receipt. The first server read the entire test body and never responded;
the second read the headers but not the 32 MiB streaming body (the client did
not finish sending); the third read the body and reset the socket before the
deadline. The deadline cases used 1 s, shorter than the socket idle timeout.
Observed chains below are outermost first, **not** a list of accepted causes.

| POST failure | macOS / CPython 3.12.13 / OpenSSL 3.5.6 | Linux amd64 / CPython 3.12.16 / OpenSSL 3.5.10 | Diagnostic on both |
| --- | --- | --- | --- |
| Watchdog in response wait | `ResponseWaitDeadline ← BrokenPipeError` | `ResponseWaitDeadline ← ConnectionResetError` or `← BrokenPipeError` (2 and 3 of 5 independent review runs) | INFO `settled empty` after GET |
| Watchdog in write | `BuildTimeout ← BrokenPipeError` | `BuildTimeout ← BrokenPipeError` | WARNING `uncertain` before GET |
| Peer reset | `RemoteDisconnected` | `RemoteDisconnected` | WARNING `uncertain` before GET |

From `hub/`, `python -m pytest -q -p no:cacheprovider` on
`tests/test_build_worker.py tests/test_image_executor.py tests/test_builds.py tests/test_build_ownership.py tests/test_image_jobs.py`:

- macOS, `/tmp/review-venv/bin/python`: **560 passed, 2 warnings in 53.23 s**.
- Docker `--platform linux/amd64`, `python:3.12-slim`, read-only source copied
  to `/w`, frozen `uv sync --extra dev` in `/v`: **560 passed, 2 warnings in 102.95 s**.

Both warnings are dependency deprecations in websockets/uvicorn. Run the first
module with `-k real_tls -rP` for the captured chains (3 passed on each OS).
Ruff check and format check passed on all three changed Python files.

After independent review and an owner-approved rollout, correlate worker
outcomes with existing Hub request timing and journal progress. Check for
continued polling and count INFO timeouts as latency incidents; do not infer
healthy infrastructure or a passing C8 window from a lower log severity.
