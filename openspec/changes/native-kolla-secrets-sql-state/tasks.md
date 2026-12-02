## 1. Contracts and schema

- [ ] 1.1 Resolve recorded rollout and custody questions; confirm the additive model, exact identities and safe/encrypted field allowlists against the pinned source inventory.
- [ ] 1.2 Add the Hub MariaDB native state schema, immutable imports and activation marker through drained-writer bootstrap. Validate fresh, legacy-empty, interrupted, mismatched and populated schemas; fail closed on unsupported state and downgrade.
- [ ] 1.3 Add the read-only migration inventory and audited offline import/reconciliation workflow. Preserve history, unresolved holds and nondecreasing grant usage; prove guarded rollback and paired restore.

## 2. Hub and operator boundaries

- [ ] 2.1 Switch Hub execution, settlement, admission, resume and delete to the same SQL-backed environment, resource ledger and native API journal. Remove Hub file checkpointing, operator-root paths and flock; keep the standalone file-backed CLI.
- [ ] 2.2 Gate each external mutation on an acknowledged one-shot intent, original authority and a durable environment fence. Implement monotonic grant debits, exact replay, no reissue/expiry takeover and explicit HOLD evidence/release rules.
- [ ] 2.3 Reuse authenticated encryption with independent native keys for allowed SQL fields; keep per-run private keys ephemeral. Preserve strict host pinning, caller/resource identity, expiry, secret-free logs/API/env and exact worker credential/resource cleanup.
- [ ] 2.4 Add operator-only static material generation/import and a designated single-host prepare/enroll flow. Prove normal standalone preparation still works without any Hub changes.

## 3. Kolla and qualification

- [ ] 3.1 Render approved inputs from `passwords.yml` into private controller-local files, with role prechecks, complete generation rollout and an API-only read-only mount. Keep publisher/mTLS server credentials outside API access; prohibit legacy bind and env secret payloads.
- [ ] 3.2 Add targeted tests against disposable MariaDB with three independent processes and disjoint local staging. Cover last grant unit, duplicate and conflicting requests, stale executors, failed checkpoints, settlement faults, backup/import and fencing on uncertain failover. Test synthetic Kolla rendering and leakage boundaries.
- [ ] 3.3 Update installation/architecture/testing instructions in the implementation change. Document candidate/legacy writer exclusion, roll-forward/disable and exact cleanup, storage and worker prerequisites; add the accepted checklist item without altering existing items.
- [ ] 3.4 Obtain separate approval for implementation release and production/provider actions. Use canonical Kolla to qualify the three-controller topology, exact namespace share and trusted-service boundary, dedicated worker SG, external API behavior, HOLD and cleanup, preserving pre-cutover reads. Record actual evidence before claiming any GATE.
