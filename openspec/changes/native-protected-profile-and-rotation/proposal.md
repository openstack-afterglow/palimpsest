## Why

NI-01 reached native SQL activation on 2026-12-08, and then the first CPU canary was impossible for two independent reasons found in the 0.3.36 Hub and 0.3.40 role source:

1. **Protected project:** the activated profile and environment belong to the Hub service project, which is listed in `PALIMPSEST_HUB_PACKAGE_FORBIDDEN_PROJECT_IDS`.
   - **Why it lives there:** activation requires the environment share to equal the namespace publication share, and `cloud env up --share` binds only a share of the authenticated project.
   - **Conflict:** native routes and their background re-checks depend on the ordinary member validation, which rejects protected projects, while native execution requires the caller to be exactly the profile identity. No caller can ever pass.
2. **Credential validity:**
   - **Create-time floor:** native create requires the worker CA and leaf to remain valid past `max(now + 48 h, grant.cleanup_expires_unix)`.
   - **No rotation path:** the worker leaf lasts at most seven days and its fingerprint is pinned in the SQL preparation record, but only the enrollment import inserts preparation records. An activated environment therefore cannot rotate its credentials and becomes permanently unusable at leaf expiry.
   - **Unusable grants accepted:** grant registration also accepts windows that the bound CA or leaf cannot cover. The production grant registered on 2026-12-08 could never admit a create.

## What Changes

- **Single SQL binding:** one SQL binding per environment (generation, credential generation, profile digest, project, user, share, export, manifest digest) replaces the activation receipt's profile map as the only admission authority. It is superseded only by audited offline receipts.
- **Native principal:**
  - a native-only principal admits the exact binding identity of an enabled, manifest-bound profile inside a protected project;
  - only the protected-project predicate is dropped; every other owner check and credential veto stays, and actions are intersected with the native route set;
  - every native re-check site uses it, while ordinary routes and services keep the protected-project refusal;
  - project-image grants are refused for manifest-bound profiles.
- **Rotation and manifest binding:**
  - an offline `rotate-preparation` procedure renews the CA, worker leaf and credential generation for a drained activated environment without repeating activation;
  - a separate offline `bind-manifest` procedure binds the exact image a protected profile may run.
- **Grant validity:** run grant registration and selection refuse windows not covered by the bound CA and leaf validity, including the 48-hour create floor at the grant's latest create time. Cleanup-only grants stay usable for recovery.

## Capabilities

### New Capabilities

- None.

### Modified Capabilities

- `native-hub-state` (introduced by `native-kolla-secrets-sql-state`): adds the SQL binding, preparation rotation, manifest binding and run grant validity coverage.
- `scoped-package-capabilities`: adds the narrow native profile identity admission inside protected projects.

## Impact

- **Hub authorization:** `auth.py` validation with explicit predicates and a native principal; native routes; `_caller`, `_authorize`/`native_authorize_image`; preflight, `_initial_reports`, migration and composition launch gates and image resolution.
- **Native SQL:** an additive binding table, the `palimpsest_native_admit` change, the grant routine validity and project-image rules, and the new rotation and manifest-binding routines with receipts.
- **Tooling and docs:** operator CLI, preparer and Kolla staging for a second generation, docs and contract tests.
- **Rollout:** requires a Hub image release and rollout (production runs 0.3.36).
- **Unchanged:** public package, publication or key authority, Keystone policy and the protected lists themselves.

No source, schema, credentials, configuration, provider resources, production state or `spec.md` change is made by this proposal.
