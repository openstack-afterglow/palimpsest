## 1. Design and prerequisites

- [x] 1.1 Translate the recorded M52-05 owner decisions into this proposal, design and requirement deltas; preserve the absent-broker refusal.
- [ ] 1.2 Obtain independent design review. Confirm the prerequisite `add-devcontainer-json-support` requirement names and archive order, M4/M5.1 clearance, and M52-05, GATE-05 and FINAL-03 evidence boundaries.
- [ ] 1.3 **Broker decision required.** Select and independently qualify the confined owner-authenticated SSH/console runtime and trusted guest identity/control/delivery path in separate scope. Keep managed launch and resume fail-closed until qualified.
- [ ] 1.4 **Cloud operator and owner approval required.** Qualify Cinder ownership/lineage, provisioning, direct API fencing (including the owner's own direct delete), exact stale-attachment cleanup and device RO. Qualify Manila share and subdirectory custody, logical count/GiB accounting, issuer isolation, path/OSD caps and grant revocation/session fencing. Obtain separate owner decisions on the M4-10 idle exception and whether to enable departed-owner destruction; keep destruction disabled without approval. No cloud effects in the design task.

## 2. Source implementation

- [ ] 2.1 Preserve the closed versioned converter. Reuse the local logical-name, lexical target and CLI volume-token rules without inheriting local runtime or deletion behavior. Seal typed mount intents in the private job profile and keep build/OCI/public output unchanged.
- [ ] 2.2 Add additive exact-owner volume, attachment, quota and effect-ledger state; immutable intent and replay checks; offline bootstrap/migration and guarded downgrade. Keep boot/upper ownership and volume cleanup separate.
- [ ] 2.3 **After 1.4.** Implement scoped list/show/delete, aggregate boot/data quota and direct ownership/lineage checks. Add the separate audited departed-owner route only if approved, with Keystone checks at admission and under the delete fence. No volume lookup or mutation during unqualified managed launch.
- [ ] 2.4 **After 1.4.** Implement provider adapters, stale-attachment reconciliation and provider-only delete proof. Keep idle auto-shelve off pending the M4-10 decision. Preserve owned volumes on failed launch, settle proven external absence and block on uncertain detach. Keep local cascade flags unchanged; reject Hub instance DELETE query/body.
- [ ] 2.5 **After 1.3 and 1.4.** Wire the trusted guest runner, no-follow targets, first-RW root initialization, enforced RO, isolated CephX issuer and grant delivery/fencing, mount/device exclusions and stop/resume readiness checks.
- [ ] 2.6 Wire SDK, CLI and Hub `/app` parity, exact selector/CLI assertion handling and safe receipts. Document user backup responsibility and display **No backup** before create/select and in inventory/detail. Update affected architecture, CLI/API contracts, changelog, migration and handoff during implementation.
- [ ] 2.7 **Cross-repository approval required.** Add matching deployed Afterglow dashboard controls and document the exact product surface and errors; local Hub `/app` is parity only.

## 3. Source verification

- [ ] 3.1 Cover the converter acceptance/denial matrix, native grammar parity, target boundaries, eight-slot limit, explicit selector completeness, policy version and no worker/runtime data leak. Assert broker-absent 409 for qualified input with and without selectors with zero allocation/reservation/credential calls.
- [ ] 3.2 Cover direct first-use ownership/lineage, cross-project refusal, combined quota and replay, direct provider effects, stale attachments, Cinder exclusivity and Manila concurrency. Verify conditional operator cleanup and Keystone rechecks, and distinguish exact cross-project absence from transfer or ambiguous observations.
- [ ] 3.3 Test trusted guest path/account checks, lexical edge codes, backend-specific empty roots, separate `remoteUser` access, capture exclusion, read-only and key isolation/revocation. Test manual stop/resume, idle shelve suppression and provider-only instance delete without claiming live proof.
- [ ] 3.4 Test API/SDK/CLI/dashboard error and **No backup** display, rejected Hub cascade selectors, unchanged local behavior, and additive migration/downgrade. Run scoped checks and obtain independent source review.

## 4. Live qualification and evidence

- [ ] 4.1 **Qualified broker and scoped VM/cloud approval required.** Record the reviewed/deployed release, authorized project/users, data IDs, VMs, attempt budget, retention and exact cleanup authority. Use deployed APIs and Afterglow dashboard; do not substitute raw provider or carrier access.
- [ ] 4.2 **Approved VM/cloud actions only.** Prove existing-ID and Hub-created data paths on both backends; writes reach intended volume, Cinder second attach is refused, Manila one writer and several readers coexist, RO writes fail at guest and storage boundaries, and a released credential cannot reach retained data. Record safe IDs, modes and outcomes, never keys.
- [ ] 4.3 **Approved VM/cloud actions only.** Prove physical detach and exact reattach with persistent data through stop/resume, refusal of explicit delete while reserved, instance delete with separate data retained, and separately authorized delete of exact disposable volumes with proven absence. Preserve unrelated resources and settle all cleanup before another allocation.
- [ ] 4.4 Record approved attachment, retention, no-backup, cleanup and dashboard evidence and obtain independent M52-05/GATE-05/FINAL-03 ruling. Design, source checks, standalone provider behavior, a baked workspace and a private writable upper do not qualify managed attachment.
