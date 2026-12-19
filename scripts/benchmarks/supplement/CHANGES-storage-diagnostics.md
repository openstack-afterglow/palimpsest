# storage_bench diagnostics (branch exp/storage-bench-diagnostics)

Trigger: 2026-12-19 campaign stopped with `sb-...-c3 not ready over SSH`; the VM was deleted so no console log survived.

## What changed (storage_bench.py)
- `Bench.diagnose()`: best-effort, read-only. Fetches the server console (tail kept <= `DIAG_MAX_BYTES` = 256 KiB) via the existing
  `cloud.console()` and, if the adapter has it, `cloud.server_info()` (new, read-only `SdkCloud` method: status, vm_state, task_state,
  power_state, fault, host, timestamps). Saves `diagnostics-<name>.json` in the campaign dir with mode 0600 and writes a
  `server_diagnostics` ledger event (file path, byte count, status/fault/host, errors). Once per server.
- Called when a client fails SSH readiness (before the Stop) and, for any `stopped`/`failed` run, for every owned server
  right before `cleanup()` (`diagnose_all`). Not called for `complete`/`window_end`.
- Any exception in diagnostics is swallowed (ledgered as `server_diagnostics_failed` if possible); cleanup order, deletes,
  retention, windows, C8 overlap, Ceph admission are untouched. No retries, no replacement VMs, no new create/delete calls.
- `client_ready` now also carries `ready_after_s` (seconds from start of the SSH-readiness phase).

## Guest-side evidence on client readiness failure
Two consecutive 2026-12-19 runs stopped on client SSH readiness despite obtaining the console host key.
Other clients were ready after roughly 3.3 minutes.
A stalled or failed cloud-init apt step is a hypothesis, not a confirmed cause.

Before the existing readiness `Stop`, the harness uses the same SSH remote to capture cloud-init status and log tails, installed package status, system state, DNS and network configuration, apt source lines and file names, and a read-only `apt-get -s install fio` simulation.
Each probe has a 15-second SSH timeout (up to about 150 seconds of added failure-path time); apt simulation also has a 10-second guest timeout.
Both streams are capped and the entire mode-0600 `diagnostics-<name>-guest.json` is at most 256 KiB.
The `guest_diagnostics` ledger entry points to the file; nonzero exits, timeouts, and exceptions are recorded without changing the Stop, cleanup order, or retention.
No new provider calls are made.
The `final` event on readiness failure includes the last readiness SSH exit code (null on timeout), a bounded stderr tail, and whether the last attempt timed out, failed at SSH, or reached the guest but failed the READY check.
This classification alone does not identify an apt failure.

## Proposal only — optional guest-side setup retry (owner approval required)
If diagnostics establish a transient package-install problem, consider an opt-in, time-bounded setup retry over authenticated SSH before declaring the client not ready.
First confirm cloud-init is no longer running package setup; then retry installation of the required packages with bounded apt retries and re-run the existing readiness check.
Do not replace the VM.
This is not implemented and needs explicit owner approval before adoption.

`Bench.run()` calls `provision()` (which includes readiness) before `control_plane()` and `mount()`, and only then calls the measured `single()`, `qd_sweep()`, and `scale()` fio phases.
Setup time is not measured in those fio results.
A retry would nevertheless change provisioning time and which campaigns reach measurement, could leave less time in the campaign window, and would need to be recorded for comparability.

## Tests
`test_storage_bench.py`: 4 new fake-adapter tests (console saved 0600 before cleanup, size bound, console/info failures don't block
cleanup, write failure swallowed).
Guest-side fake tests cover collection before Stop, bounded JSON and mode, nonzero exits/timeouts/exceptions, final readiness outcome, file write failure, and unchanged cleanup order and retention.
All 15 tests pass offline.

## Adoption
The pinned copy that is running experiments is NOT changed. To use this version the owner must re-pin: update pins.json
with the new sha256 of storage_bench.py (below) — pins are not touched here.

sha256(storage_bench.py) = a85f108ed0f3075a549db11253b9953578acb954ed41f2e73c526534c87aeea1
Baseline (currently pinned/running, commit 9dc9dd7) sha256 = 866c5fdc1943eaaf53d2cf3c01bb89e1f80b2dc46f910c8361b7296dae4db534

Ruff: `check` passes; `format --check` was not applied because the baseline file already isn't ruff-formatted (kept the diff minimal).
