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

## Tests
`test_storage_bench.py`: 4 new fake-adapter tests (console saved 0600 before cleanup, size bound, console/info failures don't block
cleanup, write failure swallowed). All 9 tests pass offline.

## Adoption
The pinned copy that is running experiments is NOT changed. To use this version the owner must re-pin: update pins.json
with the new sha256 of storage_bench.py (below) — pins are not touched here.

sha256(storage_bench.py) = 599fd0a6245139113bc8455740e62ed1dbf58b9dd53e7d3552012ccc2cef04f9
Baseline (currently pinned/running, commit 9dc9dd7) sha256 = 866c5fdc1943eaaf53d2cf3c01bb89e1f80b2dc46f910c8361b7296dae4db534

Ruff: `check` passes; `format --check` was not applied because the baseline file already isn't ruff-formatted (kept the diff minimal).
