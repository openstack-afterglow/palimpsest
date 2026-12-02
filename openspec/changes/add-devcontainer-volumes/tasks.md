## 1. Design and prerequisites

- [x] 1.1 Translate the recorded M52-05 owner decisions into this proposal, design and requirement deltas; preserve the absent-broker refusal.
- [ ] 1.2 Obtain independent design review. Confirm the prerequisite `add-devcontainer-json-support` requirement names and archive order, M4/M5.1 clearance, and M52-05, GATE-05 and FINAL-03 evidence boundaries.
- [ ] 1.3 **Broker decision required.** Select and independently qualify the confined owner-authenticated SSH/console runtime and trusted guest identity/control/delivery path in separate scope. Keep managed launch and resume fail-closed until qualified.
- [ ] 1.4 **Cloud operator and owner approval required.** Qualify Cinder custody, empty-disk provisioning, exclusive attach and device RO; confirm Manila project share, authoritative logical quota, path and OSD isolation, identity enrollment, revocation and session fencing. Keep unqualified backends unavailable; no cloud effects in the design task.

## 2. Source implementation

- [ ] 2.1 Preserve the closed versioned converter. Reuse the local logical-name, lexical target and CLI volume-token rules without inheriting local runtime or deletion behavior. Seal typed mount intents in the private job profile and keep build/OCI/public output unchanged.
- [ ] 2.2 Add additive exact-owner volume, attachment, quota and effect-ledger state; immutable intent and replay checks; offline bootstrap/migration and guarded downgrade. Keep boot/upper ownership and volume cleanup separate.
- [ ] 2.3 Implement scoped volume CRUD, backend quota preflight/reservations, and explicit launch selectors. Recheck project/user/role and backend authority under leases. Do not query or mutate volume resources during unqualified managed launch.
- [ ] 2.4 Implement Cinder and Manila provider adapters, durable race/ambiguity reconciliation and no-cascade lifecycle. Preserve new owned volumes on failed launch; block on unproven detach. Keep local `rm --volumes` and `compose down --volumes` unchanged and absent from Hub instance delete.
- [ ] 2.5 Wire the separately qualified trusted guest runner, no-follow targets, enforced read-only control, per-attachment CephX delivery/fencing, mount/device exclusions and readiness checks through stop/resume/delete.
- [ ] 2.6 Wire SDK, CLI and Hub `/app` parity, exact selector/CLI assertion handling and safe receipts. Document user backup responsibility and display **No backup** before create/select and in inventory/detail. Update affected architecture, CLI/API contracts, changelog, migration and handoff during implementation.
- [ ] 2.7 **Cross-repository approval required.** Add matching deployed Afterglow dashboard controls and document the exact product surface and errors; local Hub `/app` is parity only.

## 3. Source verification

- [ ] 3.1 Cover the converter acceptance/denial matrix, native grammar parity, target boundaries, eight-slot limit, explicit selector completeness, policy version and no worker/runtime data leak. Assert broker-absent 409 for qualified input with and without selectors with zero allocation/reservation/credential calls.
- [ ] 3.2 Cover exact-owner and cross-project refusal, quota aggregation/races/cap, replay/idempotence, delete races, Cinder exclusivity, Manila one writer plus readers, RO grants, and ambiguous provider outcomes/no retries.
- [ ] 3.3 Test trusted guest path/account checks, mount namespace and capture exclusion, read-only enforcement prerequisites, credential redaction and revocation behavior, plus Cinder/Manila fixture-backed stop/resume and failed cleanup. Distinguish source fixture results from provider or guest proof.
- [ ] 3.4 Test API/SDK/CLI/dashboard error and **No backup** display, rejected Hub cascade selectors, unchanged local behavior, and additive migration/downgrade. Run scoped checks and obtain independent source review.

## 4. Live qualification and evidence

- [ ] 4.1 **Qualified broker and scoped VM/cloud approval required.** Record the reviewed/deployed release, authorized project/users, data IDs, VMs, attempt budget, retention and exact cleanup authority. Use deployed APIs and Afterglow dashboard; do not substitute raw provider or carrier access.
- [ ] 4.2 **Approved VM/cloud actions only.** Prove existing-ID and Hub-created data paths on both backends; writes reach intended volume, Cinder second attach is refused, Manila one writer and several readers coexist, RO writes fail at guest and storage boundaries, and a released credential cannot reach retained data. Record safe IDs, modes and outcomes, never keys.
- [ ] 4.3 **Approved VM/cloud actions only.** Prove physical detach and exact reattach with persistent data through stop/resume, refusal of explicit delete while reserved, instance delete with separate data retained, and separately authorized delete of exact disposable volumes with proven absence. Preserve unrelated resources and settle all cleanup before another allocation.
- [ ] 4.4 Record approved attachment, retention, no-backup, cleanup and dashboard evidence and obtain independent M52-05/GATE-05/FINAL-03 ruling. Design, source checks, standalone provider behavior, a baked workspace and a private writable upper do not qualify managed attachment.
