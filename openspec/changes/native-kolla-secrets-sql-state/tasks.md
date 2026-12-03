## 1. Contracts and schema

- [ ] 1.1 Resolve recorded rollout and custody questions; confirm the additive model, exact identities and safe/encrypted field allowlists against the pinned source inventory.
- [ ] 1.2 Add additive native schema, least-privilege accounts and activation marker through explicit offline commands excluded from automatic Kolla bootstrap. Preserve legacy journal bytes. Validate fresh, legacy-empty, interrupted, mismatched and populated schemas and guarded downgrade.
- [ ] 1.3 Add read-only migration inventory/recovery digests, audited offline import/reconciliation and flock-protected handoff tombstone. Retire legacy grant/key copies. Preserve holds, history and grant floors; test interrupted handoff, current and legacy CLI refusal, rollback and paired restore.

## 2. Hub and operator boundaries

- [ ] 2.1 Switch Hub execution, settlement, admission, resume and delete to the same SQL-backed environment, resource ledger and native API journal. Remove Hub file checkpointing, operator-root paths and flock; keep the standalone file-backed CLI.
- [ ] 2.2 Gate each mutation on an acknowledged one-shot intent, original authority and a durable environment fence. Keep the global admission lock, Galera gating writes and causal reads; implement exact replay, no expiry takeover, monotonic debits and audited HOLD/reconciliation with a non-authoritative local receipt spool.
- [ ] 2.3 Reuse authenticated encryption with independent key IDs and epoch cutoffs; keep per-run private keys ephemeral. Preserve strict pins, exact ownership and cleanup, certificate validity/renewal, secret-free logs/API/env and drained rotation.
- [ ] 2.4 Add operator-only material generation, grant registration/selection/suspension/revocation and the designated prepare/enroll flow. Prove standalone preparation works without Hub changes but refuses a handed-off environment.

## 3. Kolla and qualification

- [ ] 3.1 Render controller-local read-only API inputs and preparer-only worker TLS keys from `passwords.yml`. Keep publisher secrets out of the API, prohibit legacy bind and env secret payloads, and precheck that all API containers are stopped and native disabled before explicit offline work.
- [ ] 3.2 Use disposable MariaDB with three independent processes plus separate ProxySQL/Galera failover coverage. Test privilege boundaries, grant events and collisions, last-unit/replay/DELETE behavior, canonical digest parity, stale executors, SQL-loss evidence spool, known rollback versus unknown commit and settlement faults. Test synthetic Kolla render/offline guards and leak/expiry/rotation rejection.
- [ ] 3.3 Update installation/architecture/testing instructions in the implementation change. Document candidate/legacy writer exclusion, roll-forward/disable and exact cleanup, storage and worker prerequisites; add the accepted checklist item without altering existing items.
- [ ] 3.4 Obtain separate approval for implementation release and production/provider actions. Use canonical Kolla to qualify the three-controller topology, exact namespace share and trusted-service boundary, dedicated worker SG, external API behavior, HOLD and cleanup, preserving pre-cutover reads. Record actual evidence before claiming any GATE.
