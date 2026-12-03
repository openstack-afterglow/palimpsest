## Why

Palimpsest 0.3.34 requires the Hub's SQL native journal and a separate writable operator tree to agree. Independent private trees on three API controllers cannot enforce one grant budget or preserve HOLD across a failover. A shared private filesystem would also put static keys and every runtime checkpoint in one additional HA dependency.

## What Changes

- Move native instances, resume requests, the run journal, environment, preparation, grant usage, effect intents, settlement and HOLD to canonical tables in the dedicated `palimpsest_native` database on the Hub MariaDB cluster. Preserve original general-Hub native rows as historical import evidence without dual-writing; use durable environment fences, not shared/local flocks.
- Render static native inputs from Kolla `passwords.yml` into private controller-local files, with an API-only read-only mount. Keep per-run private keys out of SQL and use the Hub's authenticated-encryption mechanism with an independent key for narrowly scoped sensitive run evidence.
- Preserve the original caller, finite approval, exact publication binding, strict worker pinning, one-shot provider effects, retained resume and explicit exact-owned cleanup. Keep standalone operator preparation usable without MariaDB or Kolla.
- Specify explicit offline additive bootstrap/import and a durable legacy handoff, least-privilege runtime/operator SQL access, targeted ProxySQL/Galera failover tests and separately approved live three-controller qualification. Offer checklist placement options and draft unchecked `M51-06` in the design only.

## Capabilities

### New Capabilities

- `native-hub-state`: custody, transactional native state, crash recovery and migration for `/v1/native-instances`.

### Modified Capabilities

- `native-worker-ownership`: extend the no-local-flock SQL authority requirement to Hub operator-native operations without changing the existing HTTPS build-worker protocol.

## Impact

Future changes affect Hub native services/models/bootstrap, CloudEnv and the operator CLI boundary, and the Kolla API role. The global publication cutover still requires exact namespace-backed Manila storage and separately approved provider actions. No source, schema, credentials, config, provider resources, workloads, production state or `spec.md` change is made by this proposal.
