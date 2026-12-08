## 1. SQL binding

- [x] 1.1 Add the per-environment binding table seeded from activation; switch `palimpsest_native_admit` and native reads to it; additive offline schema change (`schema upgrade-binding` for active ledgers). No writer-protocol bump: routines are DB-resident and replaced by the upgrade, and older Hub images call identical routine signatures, so a downgraded image cannot bypass the binding.
- [x] 1.2 Add the offline `bind-manifest` routine, operator CLI and receipt (exact image id, manifest digest, storage binding; readability checked by applying `image_readable` with the binding identity to the Hub row, whose visibility, project and storage binding are recorded; drained; no selected run grant).
- [x] 1.3 Tests: admission accepts only the current binding digest; rotation identity or manifest changes refused; `bind-manifest` refusal paths.

## 2. Native principal

- [x] 2.1 Add the native principal (`validate_package_owner(..., native_identity=...)` with only the protected-project predicate dropped; all later checks executed) and the native action intersection including launch-gate reads.
- [x] 2.2 Switch every native re-check site (`_caller`, `_authorize`/`native_authorize_image`, preflight, `_initial_reports`, migration/composition gates, image resolution) to native-only variants; ordinary services unchanged. Refuse unbound protected profiles.
- [x] 2.3 In SQL, refuse `source_project_id` grants at register, select and admission whenever the binding has a manifest digest.
- [x] 2.4 Contract tests for every positive and negative scenario, including background effect re-checks and the protected-user profile.
- [x] 2.5 Independent security review (NOT READY → fixes → READY).

## 3. Preparation rotation

- [x] 3.1 Add the offline `rotate-preparation` routine, operator CLI and receipts (CA pair + leaf + credential generation; validity recorded; old rows preserved; error rows historical only with provider absence; generation fields only).
- [x] 3.2 Preparer and Kolla flow for the new generation while drained (`material --reuse-worker-ssh-key`, `preparation-evidence`, `rotate-worker-tls`); no file replacement under a running API; the preparer reads SQL evidence and never the locked tombstone directory.
- [x] 3.3 Tests for interrupted rotation, replay, refusal paths, expired-grant retry and worker install with pinned host keys.

## 4. Grant validity coverage

- [x] 4.1 Enforce `max(expires_unix + 48 h, cleanup_expires_unix) < min(leaf, CA notAfter)` on run grant register/select; exempt only cleanup-only grants (`actions == ["cleanup"]` with `cleanup_of_grant_id`); refuse missing validity; strict comparison at create for CA and leaf. Activation no longer requires a selected run grant (admission still does).
- [x] 4.2 Tests for leaf-limited, CA-limited, late-create 48-hour floor, missing evidence, cleanup-only and valid grants.

## 5. Docs and release

- [x] 5.1 Update install guide, CLI reference, ARCHITECTURE and handoff with the operator order: upgrade binding → rotate preparation → bind manifest → stage → grant → select → enable → CPU canary.
- [ ] 5.2 Release and separately approved Hub image rollout; live canary remains a separate approval.
