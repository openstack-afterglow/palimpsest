## 1. SQL binding

- [ ] 1.1 Add the per-environment binding table seeded from activation; switch `palimpsest_native_admit` and native reads to it; additive offline schema change with downgrade refusal.
- [ ] 1.2 Add the offline `bind-manifest` routine, operator CLI and receipt (exact image id, manifest digest, storage binding; readability checked by applying `image_readable` with the binding identity to the Hub row, whose visibility, project and storage binding are recorded; drained; no selected run grant).
- [ ] 1.3 Tests: admission accepts only the current binding digest; rotation identity or manifest changes refused; `bind-manifest` refusal paths.

## 2. Native principal

- [ ] 2.1 Add `validate_native_profile_owner` with explicit predicates (only the protected-project predicate dropped; all later checks executed) and the native action intersection table including launch-gate reads.
- [ ] 2.2 Switch every native re-check site (`_caller`, `_authorize`/`native_authorize_image`, preflight, `_initial_reports`, migration/composition gates, image resolution) to native-only variants; ordinary services unchanged. Refuse unbound protected profiles.
- [ ] 2.3 In SQL, refuse `source_project_id` grants at register, select and admission whenever the binding has a manifest digest.
- [ ] 2.4 Contract tests for every positive and negative scenario, including background effect re-checks and the protected-user profile.
- [ ] 2.5 Independent security review.

## 3. Preparation rotation

- [ ] 3.1 Add the offline `rotate-preparation` routine, operator CLI and receipts (CA pair + leaf + credential generation; validity recorded; old rows preserved; error rows historical only with provider absence; generation fields only).
- [ ] 3.2 Preparer and Kolla flow for the new generation while drained; no file replacement under a running API; verify the preparer never touches the locked tombstone directory read by activation.
- [ ] 3.3 Tests for interrupted rotation, replay, refusal paths, expired-leaf HOLD order, the GPU canary reset and tombstone-directory immutability during rotation.

## 4. Grant validity coverage

- [ ] 4.1 Enforce `max(expires_unix + 48 h, cleanup_expires_unix) < min(leaf, CA notAfter)` on run grant register/select; exempt only cleanup-only grants (`actions == ["cleanup"]` with `cleanup_of_grant_id`); refuse missing validity; strict comparison at create for CA and leaf.
- [ ] 4.2 Tests for leaf-limited, CA-limited, late-create 48-hour floor, missing evidence, cleanup-only and valid grants.

## 5. Docs and release

- [ ] 5.1 Update install guide, CLI reference, ARCHITECTURE and handoff with the operator order: rotate preparation → bind manifest → stage → grant → select → enable → CPU canary.
- [ ] 5.2 Release and separately approved Hub image rollout; live canary remains a separate approval.
