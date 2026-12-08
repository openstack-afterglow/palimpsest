# Native profile admission in protected projects and preparation rotation

## Scope and evidence

This is a proposal, not implementation or rollout approval. Anchors refer to `origin/dev` `ffe8aae5` (Hub code identical to the deployed 0.3.36 image except the version string).

- Native lifecycle requires caller `(project, user)` to equal the profile identity (`native_state_runtime._plan`, `:267-271`).
- Authority is re-checked at many sites, all on the ordinary member path:
  - `_caller()` (`:405-411`) revalidates the original token with `get_package_manager_info` and performs provider calls with it through `get_os_conn`.
  - `_run` calls `_authorize` (`:1131`); `native_authorize_image` calls it before each provider effect (`:770`, `:825`, `:848`, `:1032`, `:1062`) via `fresh_writer`/`fresh_instance_controller` → `instances._fresh_subject` → `get_package_member_info` (`instances.py:59-94`).
  - Preflight (`preflight.py:32,211`), migration and composition gates (`base_migrations.py:72`, `layer_compositions.py:33`) and `_initial_reports` also re-check.
  - Routes use `_legacy_writer` (`packages:write`), `_legacy_inventory` (`packages:inventory`) and `_instance_controller` (`packages:manage|manage_own`) (`api/hub.py:458-510`).
- `validate_package_owner` (`auth.py:392-408`) raises one 403 `ADMIN_CREDENTIAL_FORBIDDEN` for a protected user, a protected project or the reader identity, **before** the enabled-state and role checks (`:409-483`). Production lists the Hub service project, which owns the publication share and therefore the activated environment. A live `GET /v1/instances` with a member token of that project returned this 403 on 2026-12-08.
- Policy actions are `packages:*`/`images:*` only (`policy.py:21-39`); there is no native action family.
- SQL admission accepts only the profile digest recorded in the activation receipt (`native_state_admission.py:149-154,178`). The digest covers the whole `NativeSQLProfile`, including generation fields (`native_state_activation.py:171`).
- Create checks `_verify_worker_tls(address, max(now + 48 h, cleanup_expires_unix))`, asserting `notBefore <= now < deadline < notAfter` for worker `ca.pem` and `server.pem` (`native_state_runtime.py:1040-1043`, `nova_native_cloud.py:1296-1316`). `_checked_signer` (`:787-802`) applies the same minimum to the staged CA with `<=` and caps CA lifetime at 30 days. The leaf cap is seven days (`native_material.py:154-155`).
- Only the enrollment import writes `palimpsest_native_preparations`; preparation evidence carries TLS fingerprints, not validity.
- A CPU-only `source_project_id` grant admits any image readable in that project (`native_state_admission.py:237-238`, `native_state_grants.py:195-199`, `published_images.image_readable`), including `internal` images of the project.

## Decisions

### 1. A native principal, separate from the ordinary member principal

- **Validation:** add `validate_native_profile_owner(user_id, project_id, binding)`. It shares the code of `validate_package_owner` but takes an explicit predicate set, and drops only the "project ∈ protected projects" predicate when `(project_id, user_id)` equals the environment binding (Decision 3). Protected user IDs, the reader identity, system admin/manager/service principals, disabled user/project/domain, `service` effective roles and the absence of a fresh effective project role are still refused, with every later check executed. No exception-based detection.
- **Actions:** the native principal receives the actions `allowed_actions(roles, project_id, user_id)` computes for its current roles, intersected with a fixed native set:

  | Route | Required action |
  | --- | --- |
  | native create and resume | `packages:write`, plus the existing launch-gate reads when the manifest needs them: `packages:read` + `images:migration_read` for migration-backed manifests, `packages:inventory` + `packages:read` + `images:composition_read` for composition-backed manifests |
  | native list and get | `packages:inventory` |
  | native delete | `packages:manage` or `packages:manage_own` |

  A reader-only role therefore cannot create or delete, and a role without the gate reads cannot launch a migration- or composition-backed manifest.
- **Marking:** the principal carries `native_profile=True` plus the binding identity. Ordinary dependencies (`get_package_manager_info`, `_fresh_subject`, ordinary routes) keep refusing protected projects and never accept this principal.
- **Native-only variants at every re-check site:** `_caller`, `_authorize`/`native_authorize_image`, preflight, `_initial_reports`, migration/composition launch gates and image resolution. Ordinary instance services never call them. Background executor re-checks during effects use the native variant, so a run is not HOLD-ed by the ordinary 403.
- **Images:** a profile bound in a protected project must be manifest-bound (non-null binding `manifest_digest`). The native principal refuses an unbound protected profile. In SQL, register, select and admission refuse `source_project_id` grants whenever the binding `manifest_digest` is non-null, mirroring runtime `_approval_source`. This needs no knowledge of the Hub's protected list, and `internal` images of the service project are not an implicit audience.
- **Resume:** admitted under the same rules as create (the existing retained/grant checks still apply). Delete through a linked cleanup grant is admitted for the same identity under the existing cleanup checks.

Rejected alternatives:
- removing the service project from the protected list: it would give every package authority to service-project tokens;
- a service or admin provider credential: it contradicts the "fresh original caller, no service fallback" custody rule;
- moving the publication share: a data migration plus a new storage qualification.

### 2. Offline preparation-generation rotation (leaf and CA together)

- **Command:** `palimpsest admin native rotate-preparation` runs under the all-controller maintenance barrier with a named operator login.
- **Unit of rotation:** one generation is a CA pair, a worker leaf signed by that CA, and the credential generation, for the same worker identity (VM, port, fixed address, host keys) rechecked by OpenStack readback. Workers trust the new CA because the rotation installs the new CA chain and leaf through the designated preparer flow while drained. Client certificates are issued by the new CA only after the rotation receipt commits.
- **Preconditions:**
  - environment `ready`/`disabled` with no operation, effect, HOLD, retained, creating, resuming or deleting row for the old generation;
  - old-generation `error`/`deleted` rows are marked historical only with provider-absence evidence; otherwise the rotation is refused;
  - the old grant is suspended, revoked or expired, and linked cleanup grants are closed.
- **Effect:**
  - insert the new preparation (with CA and leaf validity), record an immutable receipt and update the environment binding (Decision 3);
  - old rows stay for audit and recovery;
  - Kolla stages the new credential generation without replacing files under a running API.
- **GPU gate:** GPU create still requires a successful CPU canary in the same generation, so every rotation requires a new CPU canary before GPU work. This is explicit, not a regression.
- **Expired-leaf recovery:** if the old leaf or CA has already expired with work held, the operator first reconciles the HOLD with `reconcile-hold` and a terminal outcome backed by provider evidence independent of worker TLS. If exact resources remain, `authorize-held-cleanup` uses a cleanup-only grant, which Decision 4 does not subject to credential validity. Only then does the operator rotate. Rotation never clears a HOLD by itself.

### 3. One SQL binding per environment

- **Binding:** store the current binding per environment in SQL: `{generation, credential_generation, profile_digest, project_id, user_id, share_id, export, manifest_digest}`. The activation receipt seeds it. Only a rotation receipt or a `bind-manifest` receipt supersedes it, each limited to its own fields.
- **Readers:** `palimpsest_native_admit` and the native principal both read this binding instead of the activation receipt's profile map. There is no second authority source.
- **What rotation may change:** only `generation` and `credential_generation`. Any change of project, user, share, export or manifest digest is refused by rotation.
- **Manifest binding is a separate audited operation:** `palimpsest admin native bind-manifest` runs under the barrier with a named operator login.
  - **Receipt:** it names the exact published image (id, `manifest_digest`, `storage_binding`).
  - **Readability check:** the routine has no token, so it reads the Hub database row and applies `image_readable` with the binding identity. The receipt records the row's visibility, project and storage binding so a later reviewer can replay the check.
  - **Scope:** it supersedes only the binding `manifest_digest` and profile digest, and requires a drained environment with no selected run grant.
  - **Purpose:** this separates credential maintenance from image approval.

### 4. Grants must fit credential validity

- **Run grants:** register and select refuse unless `max(expires_unix + 48 h, cleanup_expires_unix) < min(leaf_notAfter, ca_notAfter)`, using strict `<`. The latest create admitted by the grant (at `expires_unix`) still satisfies the create-time floor `now + 48 h < notAfter`, and cleanup ends before either certificate expires. No extra margin is added. Clock trust relies on the existing trusted-UTC operator requirement, because the worker evaluates its own clock (`nova_native_cloud.py:1308`).
- **Cleanup-only grants:** defined exactly as linked grants whose `actions` are `["cleanup"]` and which carry `cleanup_of_grant_id` (the `_eligible` branch, `native_state_cleanup.py:71-72`). They never create, and the delete path does not check worker TLS (`native_state_runtime.py:1039-1044`), so they are not subject to credential validity. Any other grant is a run grant. This keeps recovery possible after leaf expiry.
- **Missing values:** if validity evidence is missing (all pre-rotation generations), run grants are refused. The current production generation `p20261206` therefore needs rotation before any new run grant.
- **Errors:** the error text names the limiting certificate.
- **Create-time floor:** unchanged in value, but the CA comparison in `_checked_signer` becomes strict `<` for consistency.

## Risks

- **Protected-project member compute:** a member of the protected service project gains native compute, but only for the exact operator-bound identity with a manifest-bound profile, within finite grants, issuer-scoped per-run Ceph keys and HOLD/fencing. Package, publication and key authority stay refused. This needs negative tests for every other route and background site.
- **Rotation on a live worker:** done only while drained; uncertain installation leaves HOLD, never mixed pins.
- **Binding drift:** prevented by the single SQL binding. Rotation changes only generation fields; the image is changed only by the separate audited `bind-manifest` operation.
- **Preparer after activation:** the preparer flow must run without touching the locked tombstone directory that activation reads (`native_state_activation.py:179-258`); implementation must verify this.

## Verification plan

Contract tests through real FastAPI routes, synthetic Keystone and job-local MariaDB:
- **Native principal, positive:** protected-project profile identity admitted on create, resume, list, get and delete, including background effect re-checks.
- **Native principal, negative:**
  - the same token refused on image, publication, key and ordinary instance routes;
  - a profile user in the protected-user list refused;
  - reader-only role, service role, delegation, system or domain scope and stale membership refused;
  - an unbound protected profile refused;
  - migration- or composition-backed manifests without gate reads refused;
  - `source_project_id` grants refused for a manifest-bound binding.
- **Binding:** rotation refuses identity or manifest changes; `bind-manifest` refuses unreadable images and selected run grants; SQL admission accepts only the current digest.
- **Rotation:**
  - refuses undrained, held, retained and unresolved-error states;
  - leaves old rows intact;
  - the expired-leaf recovery order works with a cleanup-only grant;
  - the GPU gate requires a new CPU canary.
- **Run grant validity:** leaf-limited, CA-limited, late-create 48-hour floor and missing-evidence run grants refused; cleanup-only grants not subject to the rule; valid grants accepted.

Live qualification stays separately approved.
