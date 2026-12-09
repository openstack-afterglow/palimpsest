## 1. Worker package installation

- [x] 1.1 Add `rotate-worker-package`. It checks barrier proof, drained evidence, the reviewed local package digest, an unchanged runtime and the environment-root layout, then performs a provider readback and connects over pinned SSH.
- [x] 1.2 The root worker helper checks the service binding, the running unit and the TLS pins. It then performs the journaled source swap, verifies the import origin, restarts the unit and verifies the served leaf with client authentication. A failure after the swap leaves the unit stopped.
- [x] 1.3 Share the bootstrap binding and TLS probe helpers with `rotate-worker-tls`.

## 2. SQL package rotation

- [x] 2.1 Generate both rotation routines from one template. Add `palimpsest_native_rotate_package`, which keeps the credential generation and TLS pins, changes only the package pins and `rotated_from`, and writes a `rotate-package` receipt.
- [x] 2.2 `rotate-preparation` dispatches by evidence schema.
- [x] 2.3 Add `schema upgrade-rotation` for active bound ledgers.

## 3. Tests and docs

- [x] 3.1 Unit tests for the operator command, refusal paths, the worker swap and restart order, and CLI dispatch.
- [x] 3.2 MariaDB tests for package rotation, replay, refusals, drain, a later TLS rotation and the routine upgrade.
- [x] 3.3 Install guide, CLI reference, ARCHITECTURE and changelog.
- [x] 3.4 Release 0.3.43, then the Hub rollout and production package rotation (2026-12-09). The live CPU canary `feaf1946…` succeeded with exact cleanup.
