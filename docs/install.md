# Detailed installation and configuration guide

## 0.3.35 transition note — not rollout authorization

The approved publication cutover applies to **all future publications** at the
0.3.35 deployment. New writes use the qualified namespace-backed Manila share.
Keep original CAS bindings and their read path; do not copy, remap, or delete
existing content as part of this switch. Native stays disabled by default.

1. Block native and publication ingress. Drain all old and candidate Hub
   API, export, build and standalone native writers. Inventory exact resources,
   held effects, original SQL rows and private roots. Fence old binaries,
   credentials and operator processes; a new marker cannot stop them.
2. With writers stopped, capture and verify a restorable pair: the general
   Hub database **and** `palimpsest_native` together with the original CAS and
   new publication storage. Preserve routines, grants, protocol receipts,
   sealed legacy inputs, evidence spool and exact image/config identities.
3. Give runtime SQL only `SELECT, INSERT, UPDATE, DELETE` in the general schema.
   Configure the separate `palimpsest_database_bootstrap_user` and
   `palimpsest_database_bootstrap_password` before upgrade. Only the ordinary
   offline `palimpsest-hub-bootstrap` container gets the bootstrap credential;
   general Hub clients must not receive it. Preserve all original native rows.
4. Follow the [native operator prerequisites](#sdk-imagenative-integration-operator-prerequisites)
   before explicit schema bootstrap, import or activation. Ordinary Kolla
   bootstrap does not run any of these operations. Even list/get remain
   unavailable until native activates; ordinary Hub readiness is separate.
5. Verify the pinned candidate across all API controllers, verify original CAS
   reads, then enable only the approved ingress. No production MariaDB failover
   drill is authorized. Native activation and three-controller external-API
   qualification are separately gated by **NI-01**, not the M5.1 GATE.

After handoff, activation or new publication effects, roll forward or disable
native. Never reopen the original file ledger, rewind grant floors, refund a
debit or drop tables. A separately authorized paired restore requires a fresh
reconciliation of all post-snapshot provider effects and exclusive writer
authority. Leave unknown effects held rather than retrying to prove absence.

## 0.3.34 transition note — 2026-12-02 (prepared)

The client, Hub, and Kolla role default target 0.3.34. The Hub adds migration
and composition records, GitHub links and managed context records, and managed
devcontainer volume ledgers. The volume policy defaults to disabled; managed
launch and resume still refuse before contacting providers.

For an existing Kolla deployment, use this offline cutover:

1. Block ingress. Drain and stop every old Hub API, worker/export and build-worker
   container, and settle any other writer or in-flight effect.
2. With writers stopped, capture a paired SQL/CAS backup and a configuration backup.
3. Pull the pinned images. Run the new API image's `palimpsest-hub-bootstrap`
   offline, then reconfigure the API, worker/export and build-worker cohorts.
   `reconfigure` does not run bootstrap itself. `kolla-ansible upgrade` runs
   bootstrap before replacing old containers; do not use it with running writers.
4. Verify all cohorts are on the same release before reopening ingress.

Image tag warning (0.3.48 onward): the Kolla role default
`palimpsest_image_tag` is `"0.3.48"` (`deploy/kolla/ansible/roles/palimpsest/defaults/main.yml:4`),
and the API, worker/export and build-worker image refs are all built from it
(same file, lines 14-16). A build-worker-only run of `palimpsest-build-worker.yml`
includes the same role, so it pulls and starts 0.3.48 unless overridden; the
aggregate `--tags palimpsest` run moves the API and export containers to 0.3.48 too.
To keep a cohort on 0.3.47, pass explicit per-cohort overrides of the image ref
variables (for example `palimpsest_api_image_ref` and `palimpsest_worker_image_ref`
set to `ghcr.io/openstack-afterglow/palimpsest-hub-api:0.3.47` and
`.../palimpsest-hub-worker:0.3.47`), or limit the run to the build-worker play with
the build-worker ref set to the intended tag. Do not rely on the default tag for a
mixed-version set of cohorts.

Before rolling back, stop writers and run the 0.3.34 image's
`palimpsest-hub-bootstrap --check-volume-downgrade`. Stop on refusal; do not
drop ledger tables or bypass the guard. Keep publication ingress blocked for
the entire rollback window. Any image published by 0.3.32 after rollback has
no origin row. The next 0.3.34 bootstrap refuses with
`Unclassified publication after migration cutover`.

If publication occurred anyway, stop all writers, preserve paired SQL/CAS and
configuration backups, and have an operator confirm that both migration and
composition record tables are empty and every existing origin is `legacy`.
Also verify that every missing origin belongs to a publication made by 0.3.32
during the rollback, and that no existing origin has a digest mismatch. If any
check fails or cannot be proven, stop and recover from the drained-writer backup.
Start an offline MariaDB transaction and inspect the affected rows:

```sql
START TRANSACTION;

SELECT COUNT(*) FROM palimpsest_hub_migration_records;
SELECT COUNT(*) FROM palimpsest_hub_composition_records;
SELECT COUNT(*) FROM palimpsest_hub_image_origins WHERE kind <> 'legacy';
SELECT p.id, p.manifest_digest, o.manifest_digest AS origin_digest
FROM palimpsest_hub_published_images AS p
LEFT JOIN palimpsest_hub_image_origins AS o ON o.image_id = p.id
WHERE o.image_id IS NULL OR p.manifest_digest <> o.manifest_digest;
```

In the same transaction, continue only if all three counts are zero,
`origin_digest` is `NULL` for every listed row, and each row is proven to
come from 0.3.32 during the rollback window. Otherwise run `ROLLBACK` and stop.
If those checks pass, insert only the missing legacy origins:

```sql
INSERT INTO palimpsest_hub_image_origins (image_id, manifest_digest, kind)
SELECT p.id, p.manifest_digest, 'legacy'
FROM palimpsest_hub_published_images AS p
LEFT JOIN palimpsest_hub_image_origins AS o ON o.image_id = p.id
WHERE o.image_id IS NULL;

COMMIT;
```

Rerun the 0.3.34 bootstrap with writers still stopped. Publication, rollout
and production acceptance remain separate gates.

## 0.3.33 transition note — 2026-11-23 (prepared)

0.3.33 synchronizes root client and Hub metadata with the Kolla role default.
It uses Kolla's configured shard-root administrator when ProxySQL is enabled,
supplies Palimpsest's ProxySQL user mapping, and passes the named Keystone cloud
profile when the running Kolla version exposes it. Older Kolla versions retain
their full `openstack_auth` mapping and omit the undefined `cloud` argument.
No Hub schema change or offline bootstrap is added. With
`use_preconfigured_databases: yes`, the role skips database and user creation;
the operator must provision the database and service credentials separately.
Otherwise, Kolla-managed MariaDB must provide its shard-root account before
Palimpsest database preconditions run.
Publication and deployment receipts belong in the current handoff.

## 0.3.32 transition note — 2026-11-18 (UTC; prepared)

0.3.32 was prepared on 2026-11-18 and subsequently published; its dated
deployment and verification status is in the development handoff. Console
stop/resume and image-build submission use the existing lifecycle/build APIs;
the Afterglow API contract documents their integration boundaries. Native-VZ
carrier-ctime RM remains destruction-only, with no relaxed execution authority.

The subject image-quota override release adds the independent append-only
`palimpsest_hub_image_quota_overrides` table. Drain every API/export/build writer
and take the paired SQL/CAS/config backup, then run the reviewed new API image's
`palimpsest-hub-bootstrap` once offline. The table must exist before any 0.3.32
application starts; `kolla-ansible reconfigure` does not bootstrap. Roll all
application cohorts to the same reviewed release before reopening ingress.

For an app-only rollback, stop new writers before selecting the old images.
Old applications ignore overrides and enforce tier limits: raised caps stop
applying, and lowered overrides stop restricting publication. Inspect tier-only
admission before reopening. Preserve the table and its audit history for
roll-forward; never drop it or restore SQL alone. Any data restore still needs
separate approval and paired SQL/CAS/config recovery.

### Managed devcontainer volume ledgers

With all Hub API and worker writers drained and a paired SQL/CAS/config backup,
run the selected Hub release's `palimpsest-hub-bootstrap` offline. It adds
independent launch, volume, attachment, quota, and effect tables and does not
infer ownership from existing boot disks or published images. On MariaDB each
`CREATE TABLE` commits, so an interrupted bootstrap can leave some of the five
tables. Rerunning the same bootstrap resumes when every existing volume table is
empty; a partial set containing any row is a recovery error.
`palimpsest-hub-migrate-data` accepts an older source without these tables or
copies the complete set; a partial set is a recovery error. The operational
backup does not include customer volume data (**No backup**).

Before any old binary runs, disable `PALIMPSEST_HUB_DEVCONTAINER_VOLUME_POLICY_ENABLED`,
block old mutation ingress, drain all writers, and run
`palimpsest-hub-bootstrap --check-volume-downgrade` using the new binary.
The check never rewrites data, profiles, or quota. If any managed volume ledger
contains a row, do not roll back to incompatible writers. Retain all tables and
use compatible read/reconciliation tooling. Neither boot disk migration nor
rollback releases a reservation. The policy flag controls import and admission
validation only: it does not enable provider operations.
Immutable intent checks cover ORM writes and sealed replay/migration checks, not
privileged bulk SQL. Do not edit the ledgers directly.

### Subject image-quota overrides

Bootstrap creates the new independent table without altering tier policies,
tier assignments or published images. It has no foreign keys into old tables.
Offline `palimpsest-hub-migrate-data` accepts older sources without the table
and validates/copies its full history when present. No production migration
or quota change is performed by these instructions.

A current human system administrator with a project-scoped original Keystone
token and `system:manage` can replace all three limits for one exact subject and
visibility. Users own private/public limits; projects own internal limits.
Free and paid subjects both support overrides, without changing billing tiers,
global policies, seeds or other subjects. A limit is a nonnegative integer up to
`2**63 - 1`; explicit JSON null means unlimited. All three fields are required.
Lowering never deletes existing images. New publications face the effective
chain/source caps; new names face the effective count cap, while existing-name
versions keep the existing count exception.

| Route | Effect |
| --- | --- |
| `PUT /v1/admin/image-quota/overrides/{user|project}/{id}/{private|internal|public}` | Replace the subject's override with `max_images`, `max_chain_bytes`, `max_source_bytes` |
| `DELETE` at the same path | Remove the override and restore current tier limits |
| `GET` at the same path plus `/history?limit=100&offset=0` | Audit entries, newest revision first; limit 1–100 |
| `GET /v1/admin/image-quota/usage?subject_kind=user&subject_id={id}` | Admin usage and effective scope limits |
| `GET /v1/published-images/quota` | Caller's own usage and effective scope limits |

Every set/removal appends `revision`, `updated_by` (admin user), `updated_at`
(UTC), `old_limits` and `new_limits`. A null limits object means tier inheritance;
an object with null field values means an unlimited override. Both usage views
include `source: "tier"` or `"override"` per scope. A tier-policy change still
affects inheriting subjects; it does not replace active overrides.
Admin history, set and removal reject ordinary members, delegated/machine
credentials and system/domain-scoped tokens. Existing admin routes retain their
same authorization. Responses are not cached.

Supported CLI procedure (bytes, not GiB; use `--cloud` or `PALIMPSEST_TOKEN`):

```sh
palimpsest --cloud admin-cloud admin image-quota usage user USER_ID
palimpsest --cloud admin-cloud admin image-quota set user USER_ID private \
  --max-images 3 --max-chain-bytes 1073741824 --max-source-bytes unlimited
palimpsest --cloud member-cloud published quota
palimpsest --cloud admin-cloud admin image-quota history user USER_ID private
palimpsest --cloud admin-cloud admin image-quota remove user USER_ID private
```

SDK: `HubClient.set_image_quota_override("user", user_id, "private",
max_images=3, max_chain_bytes=1073741824, max_source_bytes=None)`,
`remove_image_quota_override(...)`, `image_quota_override_history(...)` and
`image_quota_usage(subject_kind="user", subject_id=user_id)`.
`image_quota_usage()` without arguments reads own usage. Requests are not
automatically retried. After an uncertain mutation, read usage/history and
reconcile before deciding whether another explicit request is needed; repeated
set/remove requests append another audit revision.

### Native-VZ carrier-ctime destruction

The working source adds only a destruction-only canonical `rm` predicate for an
original `retained-authority-changed` HOLD: marker and failed run must agree,
the canonical run-private carrier's only differing stamp field must be ctime_ns,
and its streaming SHA-256 and every other pinned authority must still match.
The complete #119 stopped-provider/actor/network/endpoint/exclusive-root proofs,
full reload and repeated observations remain required. A stopped/absent provider
alone is not authority; a missing original provider refuses this predicate.
There is no new flag, forced stop, signal, manual marker deletion or relaxed
exec/stop/start/capture policy. Admission refusal preserves ledger/HOLD bytes;
uncertain destructive work stays held and is not blindly replayed.

As in #119, provider, disposable root, export references and leases are released,
then only the original run's marker. The canonical removed ledger and private
carrier/seed remain evidence, including pinned/current carrier stamps and the
verified digest; the custody lock and other runs' markers are never deleted.
The ctime-changing actor is unknown. This is not a cause fix or live
qualification; held mac-mini cleanup remains pending review and release.


## 0.3.31 transition note — 2026-11-17 (UTC; prepared)

0.3.31 is a prepared patch over the deployed 0.3.30 release containing both the Hub dev-resume/contention fixes and the native-VZ client HOLD-deletion fix (#119, original patch `d8d2717`), with no schema change. It is not published, deployed or live-verified. Package-key policy from 0.3.30 is unchanged.

The native-VZ change is destruction-only canonical RM of an exact proved stopped run retaining its original `stop-incomplete` HOLD. Full retained ownership, exclusive root/actor custody, a closed network and unchanged repeated observations are required. It does not adopt an unclean stop as graceful, enable start/capture or authorize manual marker deletion. Admission refusal preserves the HOLD and an uncertain provider delete is not replayed. This client-only patch has local regression-test evidence only, not live settlement qualification; it is separate from the Hub changes below.

New CPU dev instances created with the updated runner retain resume state after a command exits successfully even without a readiness probe. Every resumed boot or power-on reruns the command, including one that already finished successfully; commands that must run once must guard themselves. Existing guests are not upgraded in place. Idle auto-shelve and its cost policy are unchanged, including for guests without retained state. Older no-probe guests, first-result-error guests and GPU guests without resume state still shelve when idle and return as the bare VM with `error` / `resume_state_missing`, not a restored workload. Legacy non-restorable rows stuck in `resumed` report that error on resume or an idle ACTIVE status read.

Instance reads and owner-mutation admission allow two seconds to acquire the per-instance mutex. A busy read returns the last committed state without reconciliation or writes; it is not a fresh provider observation. A mutation refused at admission returns HTTP 409 with `Retry-After: 10` and applies no request, whether a shelve, resume or slow status read holds the mutex. Transient in-progress state conflicts also carry that ten-second retry header; permanent state conflicts do not. The CLI does not retry automatically. Other typed `MutexBusy` timeouts, including those raised after admission, receive HTTP 503 with `Retry-After: 1` from the API handler instead of HTTP 500; that response does not promise the request was not applied.

Nova actions are classified from status plus task state, not invented `SHELVING` statuses: an ACTIVE server with a shelving task is still shelving, and a SHELVED or SHELVED_OFFLOADED server with an unshelving/spawning task is still unshelving. In-flight actions must not produce false resume success or duplicate provider actions. An idle already-ACTIVE resume preserves workload status rather than waiting for a guest report when no reboot occurred. After separate publication and rollout approval, keep all API/export-worker cohorts and the build worker on the same reviewed release; a local version pin is not deployment evidence.

## 0.3.30 transition note — 2026-11-16 (UTC; deployed)

0.3.30 is a patch over 0.3.29 with no schema change. Package-key issuance and revoke (`keys:issue`, `keys:revoke`) are now member-tier actions: a project member can issue its own restricted package keys, and a manager keeps package/layer/export deletion and project management. Key listing, issuance and revocation stay owner-only for the exact project, and another owner's key is never reachable. An operator `policy.yaml` that narrowed these actions to manager keeps denying member; one that granted them to member now takes effect. Existing bearer keys keep their stored scope and actions. The release also carries the merged read-only client commands `palimpsest layer impact` and the staged compatibility diagnosis. Publication and deployment receipts remain in the [handoff](development-handoff.md).

## 0.3.29 transition note — 2026-11-15 (UTC; deployed)

0.3.29 is a patch over 0.3.28 with no API, schema or role input change. The API and export worker add log lines that name swallowed failures by exception class and Hub call site (see "Hub API and worker logs"). Log collectors that count ERROR or WARNING lines of the Hub will now see unhandled request failures and failed readiness probes that 0.3.28 logged only as INFO `status=5xx` lines or not at all. Roll all Hub cohorts together after publication.

## 0.3.28 transition note — 2026-11-15 (UTC; deployed)

The Hub dashboard adds playbook inspection and instance creation through the existing image-job and instance contracts. `GET /v1/instance-options` reads boot images, flavors, project networks and SSH key names with the original caller's token; it allocates nothing. Creation, provider advancement and removal retain the existing server-side authorization and ownership checks. No schema or Kolla role input changes. Roll all Hub cohorts together after publication. The separate local-only native VZ HOLD recovery work is not included in this release.

## 0.3.27 transition note — 2026-11-15 (UTC; deployed)

0.3.27 is a patch over 0.3.26 with no schema change and no new role input. The build worker now takes the smaller of the API's blob limit and its own output limit for an image job; on 0.3.26 and earlier a deployment with `palimpsest_build_worker_max_blob_bytes` below `palimpsest_hub_max_blob_bytes` failed every image job (registry intake, Dockerfile and Git builds) as `build_failed` before the build started. Such a deployment needs this release on the build worker; no setting has to change. The API bounds the `.dockerignore` of a Git build's repository (64 KiB, 1,000 rules); a deployment that allows Git hosts should take this release, because an unbounded rule file could keep an API worker busy. The client's experimental native VZ commit gains refusals (ordinary files named `.wh.*`, an upper that lists a path twice, a `/.plmignore` rule with the bracket `[!]`, a rule over 4096 bytes, more than 10,000 rules, or evaluation beyond its time budget). Roll the API/worker cohorts and the build worker to the same release.

## 0.3.26 transition note — 2026-11-15 (UTC; deployed)

0.3.26 is a patch over 0.3.25 with no schema change. The Kolla role gains the optional input `palimpsest_git_allowed_hosts` (default `[]`, Git builds stay off); nothing changes for a deployment that does not set it. To enable Git builds an operator sets that list and an `palimpsest_image_source_policy` rule for the base images, then reconfigures. The client's experimental native VZ commit now honours a `/.plmignore` carried by the image. Roll the API/worker cohorts and the build worker to the same release.

## 0.3.25 transition note — 2026-11-15 (UTC; deployed)

0.3.25 is a patch over 0.3.24 with no schema change and no new setting. `resume` now also starts a stopped dev instance and the instance projection gains the `resume_result` key (additive). Guests are unchanged: any dev instance that already reported a probed ready result can be stopped and resumed. Roll the API/worker cohorts and the build worker to the same release.

## 0.3.24 transition note — 2026-11-15 (UTC; deployed)

0.3.24 is a patch over 0.3.23 with no schema change, no new setting and no Hub behaviour change: only the client's `--cloud` error messages change. Roll the API/worker cohorts and the build worker to the same release so the bundled client matches.

## 0.3.23 transition note — 2026-11-15 (UTC; deployed)

0.3.23 is a patch over 0.3.22 with no schema change and no new setting. New instances get `OOMPolicy=continue` in `palimpsest-instance.service`, so an OOM kill of the command no longer stops the guest runner; instances created earlier keep systemd's default and are not restarted after an OOM kill. Roll the API/worker cohorts and the build worker to the same release.

## 0.3.22 transition note — 2026-11-15 (UTC; deployed)

0.3.22 is a patch over 0.3.21 with no schema change and no new setting. Guest results may now carry the error code `guest_setup_timeout`. Roll the API/worker cohorts and the build worker to the same release.

## 0.3.21 transition note — 2026-11-14 (UTC; deployed)

0.3.21 is a patch over 0.3.20 with no schema change and no new setting. New instances accept `restart` (`no`/`unless-stopped`); a service instance with a readiness probe now defaults to `unless-stopped`, so its long-running command is started again after an exit, crash or OOM kill. Pass `restart: "no"` (CLI `--restart no`) to keep the old one-shot behaviour. Instances created by older releases are unchanged (their guest runner has no restart loop). Roll the API/worker cohorts and the build worker to the same release.

## 0.3.20 transition note — 2026-11-14 (UTC; deployed)

0.3.20 is a patch over 0.3.19 with no schema change and no new setting. Dev instances created by 0.3.20 retain `resume.json` in the guest after their first ready report and restore from it after unshelve; instances created by older releases have no such file and stay unrestorable (delete and recreate them). The new `PUT /v1/instance-bootstrap/{id}/resume-result` is authenticated with the guest's session-report capability and accepted only while the Hub records the instance as `resumed`. GPU, cluster and service instances are unchanged. Roll the API/worker cohorts and the build worker to the same release.

## 0.3.19 transition note — 2026-11-14 (UTC; deployed)

0.3.19 is a patch over 0.3.18 with no schema change and no new setting. Found on the first real shelve: Keystone role inference adds `reader` to every token that carries `member`, and the trust connection refused any role outside the delegated set, so a trust delegating `member` could never open a connection (the same check serves image exports). `open_trust_connection` now also accepts the implied `reader` when `member` is delegated; every other extra role and the forbidden set still fail closed. A worker log line now names the reason when a delegated connection cannot be opened. Use the rollout gates below and roll the API/worker cohorts and the build worker to the same release.

## 0.3.18 transition note — 2026-11-14 (UTC; deployed)

0.3.18 is a patch over 0.3.17 with no schema change and no new setting. The system-administrator path for dev-lifecycle Trusts now refuses `palimpsest_hub_package_forbidden_user_ids` and `palimpsest_hub_package_forbidden_project_ids` exactly like the member path, and the retired-Trust sweep (which runs on every controller) skips rows another controller already revoked instead of recording `trust_unrecoverable`. Use the rollout gates below (writer drain, paired backup, no DB restore, no forced stop) and roll the API/worker cohorts and the build worker to the same release.

## 0.3.17 transition note — 2026-11-13 (UTC; deployed)

0.3.17 is a patch over 0.3.16 with no schema change and no new setting: no bootstrap is required. It lets a human system administrator who holds ordinary project roles use a project-scoped token for dev-lifecycle instance requests. Use the rollout gates below (writer drain, paired backup, no DB restore, no forced stop) and roll the API/worker cohorts and the build worker to the same release; then check the running image digests against the handoff, because the 0.3.15 pins were once lost.

## 0.3.16 transition note — 2026-11-13 (UTC; deployed)

0.3.16 is a patch over 0.3.15 and adds one table, `palimpsest_hub_instance_lifecycle`, for `lifecycle=dev` instances (idle auto-shelve). `kolla-ansible reconfigure` does not create it: run the new API image's `palimpsest-hub-bootstrap` once, offline, with every writer stopped and a paired SQL/CAS backup taken, before any dev instance is created. Existing (`service`) instances never touch the table and keep working without it. New optional settings `PALIMPSEST_HUB_SESSION_*` (see the Hub settings table) are not rendered by the Kolla role and default to a 7-day per-instance Trust, 30 s guest reports and a 120 s report age bound. The worker runs an extra `session-lifecycle` role task. Use the rollout gates below (writer drain, paired backup, no DB restore, no forced stop).

## 0.3.15 transition note — 2026-11-08 (UTC; deployed 2026-11-09)

0.3.15 is a patch over 0.3.14: staged publication payload registration and limit checks enforce byte-exact `project_id` and `created_by` equality via binary SQL casts (`cast(..., LargeBinary)`) under case-insensitive SQL collations (such as SQLite NOCASE and MariaDB/MySQL default collations). Foreign casing variants can no longer match an image or free/claim staged quota. Test limits and residuals: verified under synthetic SQLite NOCASE schema simulation; live MariaDB reproduction was not executed in CI; existing database primary key collation collision risks remain if unique identity columns use case-insensitive collations. No schema change or bootstrap run is required. Follow the 0.3.13 transition gate below as amended by the 0.3.14 note, including `/v1/published-images/quota` in step 6. Writer drain, paired backup, build-worker rollout and rollback remain required. 0.3.15 was deployed to the DMS Lab controllers on 2026-11-09 following the gate below; the paired backup was taken but never restore-tested.

## 0.3.14 transition note — 2026-11-08 (UTC)

0.3.14 is a patch over 0.3.13: the caller's quota view moves from `GET /v1/image-quota/me` to `GET /v1/published-images/quota` (no alias, so any monitor or smoke check must use the new path and expect 404 on the old one), and Hub bounds staged-but-unregistered publication payloads. The new settings are `PALIMPSEST_HUB_STAGED_MAX_BYTES` (Kolla `palimpsest_hub_staged_max_bytes`, default 214748364800, sized for the largest chain plus source any tier allows) and `PALIMPSEST_HUB_STAGED_TTL_SECONDS` (Kolla `palimpsest_hub_staged_ttl_seconds`, default 86400); the export worker also needs the TTL to expire idle staging. There is no schema change, so no bootstrap run is required; use the 0.3.13 gate below (with the new path in step 6) for backup, writer stop and rollback.

## 0.3.13 transition gate — 2026-11-08 (UTC)

This candidate contains the local reviewed line (SDK/publication source, native thirteen-action role cutover, M1 Lima VZ arm64 native root, M2 Hub image quotas/tiers, `ppi_v1_` image keys, anonymous public image reads, OCI source-closure publication) on top of the published 0.3.12 release infrastructure. Use the new immutable numeric `0.3.13` tag after exact-SHA CI and publication; published `0.3.12` is not reused. All three API/export cohorts and the separate HTTPS build-worker cohort must run the same reviewed release. Updating the operator wheel/default tag is not a rollout.

1. Record actual old/new manifests, private settings, override precedence, SQL database default charset/collation and all CAS mount identities as timestamped observations, not a standing no-writer certificate. Preserve every original row and private journal.
2. Close new ingress; stop/drain the dedicated build worker while the old API remains available for exact uncertain-claim status. Retain unknown scratch/loops/leases and do not reset or replay a claim. Then stop all API/export/upload/GC writers on all three controllers and drain already-started effects. The dedicated worker is outside the controller inventory limit and must be included through its packaged playbook.
3. During one no-writers interval capture encrypted/restricted SQL+CAS+private configuration and exact old pins. Preserve SQL database charset/collation as well as per-table DDL. A hot SQL backup or copied CAS alone is a rehearsal, not a consistent recovery point.
4. Run the new immutable API image's `palimpsest-hub-bootstrap` once against the stopped database using its private config. It upgrades the context primary key to `(project_id,digest,created_by)` and creator NOT NULL only for proven creators, adds historical image-job `visibility=internal`, then creates the dependent publication, native, quota (`palimpsest_hub_image_quota_policies`, `palimpsest_hub_image_quota_tiers`), image-key (`palimpsest_image_keys`) and source-blob (`palimpsest_hub_image_source_blobs`) tables. Unknown creators, unexpected indexes/FKs/triggers or incompatible schemas fail closed; never fabricate creator/OS/visibility facts or blindly rerun partial MariaDB DDL. `reconfigure` does not bootstrap.
5. Use canonical image-mode Kolla pull/reconfigure for the exact controller set with `--tags palimpsest --skip-tags haproxy`. Use the packaged `palimpsest-build-worker.yml` separately with `kolla_action=pull` then `reconfigure`; preserve its mounted scratch/journal/key. List the HAProxy source addresses in `palimpsest_api_forwarded_allow_ips` so anonymous per-client rate limits see real clients. No Keystone provisioning, global HAProxy edit, new Ceph issuer or native-profile activation is implied.
6. Before ingress reopen, require exact new image revisions/versions, public/direct ready, authenticated management, anonymous public list capped at 20, `/v1/image-quota/me`, key/private/global denials and cross-replica state. Rollback requires stopping every new writer, restoring the paired old SQL/CAS/config and old exact images; do not restart old workers over new publication state or erase claim history.

Image mode uses reviewed immutable image refs. Source mode requires an explicitly reviewed published full SHA and a clean separate checkout. An explicitly skipped native lane is not a native proof.

This guide covers end-user installation from PyPI or a GitHub VCS URL,
package selection, supported host/runtime combinations, external dependencies,
initial configuration, upgrades, and administrator-owned Linux deployment.
Released installations use pinned published bytes; trusted local installation below uses the actual checkout's bytes.

Palimpsest Local requires Python 3.11 or newer; Hub requires Python 3.12+.
Version 0.3.25 is published (tag `0.3.25`, PyPI `palimpsest-client` 0.3.25) and was deployed to the production Hub (three controllers and the build worker) on 2026-11-14/15 after a paired SQL/CAS backup (not restore-tested); 0.3.24, 0.3.23, 0.3.22, 0.3.21, 0.3.20, 0.3.19, 0.3.18, 0.3.17, 0.3.16 and 0.3.15 were deployed earlier (production was once found running 0.3.13, see the handoff incident note).
SDK publication and native execution remain separately qualified. Root/Hub metadata, module versions,
generated locks and Kolla image defaults move together. After formal publication,
install exact client bytes with
`uv tool install --python 3.11 palimpsest-client==0.3.32`, or install a trusted
local checkout with `uv tool install --force --python 3.11 .`.
A root wheel upgrade neither deploys Hub nor qualifies actual build/run behavior.
Git/outbound GitHub HTTPS is needed only for VCS installation.
The updated trusted checkout also installs `plm` into the same private tool or
venv bin directory, targeting the identical CLI implementation as `palimpsest`.
Help retains the canonical name. This alias must be checked against actual
installed entrypoint bytes, not inferred for older published packages.

**0.3.5 release and production:** retains the latest HTTPS-only private build plane and authorization while integrating distributed export ownership and local/client work. PyPI/GHCR publication and the controller1 Hub plus dedicated build-worker VM rollout completed on 2026-10-14; see [CI, publication and production receipts](testing.md#full-source-035-integration--local-verification), including evidence-based `claim_pending` recovery. Native KVM proof was NOT performed (repository-policy skip, as for 0.3.4); idle polling does not prove live recipe execution. Historical approval, deployment, publication and authentication receipts below retain their dated ref/resource boundary. The API never runs recipes; the CPU-only service VM receives verified HTTPS, a private keyfile and local scratch only. Follow the offline drain/schema/paired-storage restore checklist before any separately authorized rollout.

Historical DMS Lab deployment receipts preserve private listen port `18021`, internal VIP port `8021` and public `https://palimpsest.dmslab.re.kr`; later0.3.7 receipts record the shared-CAS three-controller layout. Preserve actual current operator overrides rather than infer placement from old single-controller records or role defaults. Package pinning and image selection do not restart services. Verify public readiness and authenticated build/consumer behavior after a separately authorized Kolla rollout.

Package references require a separate trusted `palimpsest_package_public_origin`; it was empty in the inspected runtime. For the Afterglow key-gateway deployment, use the approved `https://cloud.dmslab.re.kr` origin rather than inferring it from Hub Host or the internal transport. Verify nonempty exact protected IDs, current requester native project roles and original-token `/v1/projects/current` through Afterglow. Use ordinary project principals for tier acceptance, not service/system-admin bypasses; do not grant users automatically or claim health 200 proves authenticated reads/writes.

### Unreleased exact upstream image-source policy

Before deploying the source-policy cutover, configure the same explicit
`palimpsest_image_source_policy` on API and image workers. It is a canonical
`schema_version: 1`, `publisher_policy: registry-namespace`, exact
registry/namespace/repository rule DTO; the Kolla default is empty and denies
image intake. See [the complete local/Hub configuration](registries.md#upstream-image-source-admission).
The existing registry-host list remains an additional transport ceiling, not
permission for every image on those hosts.

Image jobs bind the original server-selected snapshot/digest. A caller cannot
provide that authority, and an identical request retry returns its existing
receipt rather than replacing the snapshot with a later policy. A missing,
contradictory or no-longer-current binding cannot authorize a new claim or
publication. Historical completed receipts remain historical; do not invent
policy provenance for queued/inflight legacy jobs, clear retained journals or
replay work to get around a cutover hold.

Coordinate API/worker policy rollout and preserve current pending-job custody.
Worker publication recovery must independently apply its current policy even
while an API still has an older setting; terminal settlement remains available.
Source checks and isolated fixtures do not apply this configuration to a running
service, migrate production data or authorize an operational rollout.

### Git build source allow-list (role input since 0.3.26)

`POST /v1/git-builds` stays disabled (503, with no DNS or Git call) until the
operator lists exact HTTPS Git host names in `palimpsest_git_allowed_hosts`; the
Kolla default is `[]`. The role passes the list to the Hub API only, as
`PALIMPSEST_HUB_GIT_ALLOWED_HOSTS`, and the controller precheck rejects anything
but at most 16 unique lowercase DNS names, each optionally followed by
`:port`. Listing `git.example.org` permits HTTPS fetches only on port 443;
list `git.example.org:8443` to permit only port 8443 for that entry. Git 2.37
or newer is required for DNS pinning. The Hub refuses non-public resolved
addresses, redirects and any `credential_ref`. A Git build also needs the
image-source policy above to allow the Dockerfile's base image. The anonymous
build lane cannot use private Git credentials. Which hosts to allow is an
operator decision. `examples/git-build` is a minimal context for a first build.

Before checkout, the Hub bounds Git tree size and entry count and admits only
regular files, symlinks, and submodule entries. Submodules are never initialized.
The Hub rejects escaping symlinks after checkout. This applies to anonymous and
linked builds, including managed devcontainer imports.

### Unreleased linked GitHub repositories

Bootstrap the stopped Hub database after a restorable backup. Configure these Hub API settings:

- `PALIMPSEST_HUB_GITHUB_APP_ID`: the GitHub App numeric ID.
- `PALIMPSEST_HUB_GITHUB_CLIENT_ID`: that App's client ID for device authorization.
- `PALIMPSEST_HUB_GIT_SECRET_KEY`: a dedicated 32-byte random key encoded as 64 hex characters. Provide it through secret configuration, not CLI arguments or SQL/CAS backups. Set the same key across API replicas. Rotation invalidates stored credentials and pending grants; users reconnect.

Configure the App for device flow and expiring user access tokens. Grant only read-only Contents and GitHub's implicit read-only Metadata, and install it on the target repositories. No App private key, client secret, or installation token is used. Add `github.com` or `github.com:443` to `PALIMPSEST_HUB_GIT_ALLOWED_HOSTS` for actual builds, and configure the existing build worker and exact image-source policy. The API needs HTTPS egress to `github.com` and `api.github.com`. The Hub maintenance worker needs the normal DB/CAS binding, not the App configuration or encryption key. These App settings are Hub environment inputs; this change does not wire a Kolla role or perform a rollout.

The GitHub repository owner retains backup, recovery, and access control. Hub never mirrors Git history. Link and context metadata can migrate with Hub SQL/CAS state, but encrypted credentials are not copied by `palimpsest-hub-migrate-data`; users reauthorize. App-only rollback may leave the additive tables; older workers do not process linked-context expiry.

### Unreleased GPU and fixed k3s runtime profiles

These candidate contracts are not enabled by installing the client wheel alone.
`palimpsest_instance_gpu_profiles` and `palimpsest_instance_cluster_profiles`
default to empty. Profiles require exact original project IDs and a separately
content-pinned guest image in `palimpsest_instance_base_images`; preserve existing
operator values rather than copying a historical image/flavor into production.

GPU entries pin image/flavor/PCI aliases, actual driver version and device count.
The guest base must already contain working NVIDIA driver and vendor CLI/library
1.18+. CUDA `base`/`runtime`/`devel` container tags describe application CUDA/cuDNN
components, not proof that this guest injection runtime or a compatible kernel
driver is installed. The tested CUDA12.6 devel image supplied nvcc12.6.85 and no
`nvidia-container-cli`. Do not install drivers/toolkits during measured workload
bootstrap; use a separately approved base-creation worker and immutable result.

`palimpsest_instance_oci_root_carriers` (empty by default) enables `runtime_mode=oci-root`.
Each key is the Glance UUID of a carrier boot disk; the value pins `architecture`, `os_type`,
`os_hash_algo`, `os_hash_value` and `contract`, plus `gpu_driver_version` and `disk_bytes` for a
GPU carrier. Every project that may use it must be able to read the image. Removing an entry
refuses new instances of that carrier.

<a id="oci-root-stop-signal"></a>
For a carrier rebuilt with StopSignal support, add `"supports_stop_signal": "true"` (a string) to
its pinned record to let the Hub send the image's declared signal. Leave it unset for old carriers:
their guest refuses the additional field. The signal is sent only when that pin is marked and the
completed image job recorded one. Existing disks and historical image jobs without the field keep
SIGTERM; there is no backfill.

Plan these three effects:

- **Adding or removing the marker ends creates in progress.** The marker is part of the carrier
  binding stored with each accepted create and compared again before every allocation. A create
  whose Nova server was not requested yet (provider phase `volume_preparing` or `volume_ready`)
  then fails with `create_inputs_changed`, and its prepared boot volume stays until that instance
  is deleted. Let these creates finish or delete them before changing the marker, or mark a new
  carrier image instead. Instances whose server was already requested are not affected.
- **Remove the marker before a Hub rollback.** A Hub without this feature refuses a configuration
  that contains the key and does not start. Removing it has the effect above, so drain first here too.
- **Importing an image again can make layer-only launches ambiguous.** The recorded signal is part
  of the image manifest. The same image with a declared StopSignal, imported before and after the
  image worker upgrade, has identical layers but different manifest digests. A launch that names
  only `layer_digests` is then refused with 422; name the wanted import with `image_job_id`.

Cluster entries pin image, permitted CPU flavor IDs and original projects. Only
the fixed two-node `cluster_profile` grants the whole-VM root/writable-cgroup
exception; normal CPU/GPU policy remains unchanged. Runtime inputs require the
fixed offline k3s image recipe and hash-pinned airgap archive. `cluster_server_id`
selects the same original user's unexpired server and exact retained stack, not an
arbitrary join URL/token or remote shell. See [precise execution/proof boundaries](benchmarks.md#fixed-api-k3s-qualification).

The prepared-root instance API requires a coordinated reviewed API/client source
cutover; installing a client wheel alone does not deploy it. Initial instance
creation allocates only one exact-project image-backed Cinder root and returns
while it is preparing. Pure GET observes `provider_phase=volume_ready` without
starting a VM. Explicit `POST /v1/instances/{id}/advance` with
`{"operation":"create-server","request_id":"<original UUID>","boot_volume_id":"<bound UUID>"}`
is the only first-Nova path. Nova attaches that existing volume, not an image
source. Preserve the original bootstrap expiration and all current Nova/Cinder/
GPU-host settings; this repair does not increase provider wait limits.

Deploy source-compatible callers together: record each explicit advancement
intent before sending once, then use GET-only settlement after an unknown reply.
Do not assume an older client which only creates and polls GET will start Nova.
Prepared-volume-only DELETE records cleanup intent without deleting Cinder;
when GET exposes `delete_volume_ready`, advance with `operation="delete-volume"`
and the same original request/boot identity. Unknown provider deletion remains
GET-only until actual404. `server_create_attempted=false` is a versioned no-call
certificate; null legacy/unknown state is never evidence that no server exists.
Existing server-backed DELETE may still remove Nova. This change adds private
versioned state to the existing instance spec JSON and uses `boot_volume_id`;
no new database column or raw-token persistence is required. Preserve existing
server-backed rows and uncertain journals rather than replaying old creates.
Instance creation and `advance(operation="create-server")` require current
`packages:write`. Stop, DELETE and `advance(operation="delete-volume")` admit
`packages:manage` or member `packages:manage_own`, retaining exact original
creator/project, native profile and exclusive boot-resource checks. The self
action never reaches another private creator's VM or a package/layer/export.
Before disposable API benchmark/smoke reservations, the original token must
return `packages:write` and either cleanup action from
`GET /v1/policy/capabilities`; malformed/unavailable authority stops before VM
intent/allocation. This qualifies existing authority, never grants a role.
See the [instance state and ownership contract](../ARCHITECTURE.md#instance-effects-guest-boundary-and-result-semantics).

For the fixed k3s context, set explicit matching API/worker
`palimpsest_max_context_bytes` and `palimpsest_max_context_expanded_bytes` to at
least256MiB; keep worker RUN network `none`. Larger TensorFlow contexts require
their own explicit bounds and physically reserved scratch. Increasing a logical
limit does not create disk capacity. Never prune shared caches or resize/reformat
existing disks to hide insufficient capacity.

Operator storage administration uses a separate project-scoped application
credential, not workload auth or repeated global-admin password attempts. In the
current bounded worker preparation, the required private file onwireguardserver
is `/home/pieroot/.config/palimpsest/worker-storage-clouds.yaml`, ownerpieroot,
parent0700/file0600, cloud `palimpsest-worker-storage`, `v3applicationcredential`,
verified public Keystone `/v3` andRegionOne. The token's actual project must match
the exact approved worker project before Cinder or attachment effects. Do not put
secrets in chat, persist caller tokens, change IAM, reset administrator passwords,
or fall back to a different identity after authentication fails.


### Hub liveness and readiness (0.3.6)

`GET /health` and `GET /v1/health` remain dependency-free liveness endpoints
returning `200 {"status":"ok"}`. Keep them for process-alive diagnostics;
they must not admit traffic or certify SQL/Redis/storage availability.

The released API uses `GET /v1/ready` for container health. Role templates also
select it for internal/public HAProxy probes, requiring HTTP 200, but the limited
0.3.6 production rollout deliberately skipped shared HAProxy reconfiguration.
Do not infer that installing those templates changed active loadbalancer probes.
An external monitor should check readiness directly, never substitute liveness.
Readiness is unauthenticated and is not requester/Keystone/Glance authorization,
worker execution, backup/restore, CLI byte integrity or native-runtime proof.

For anonymous external monitoring with certificate verification:

```sh
curl --fail --silent --show-error --max-time 5 \
  https://palimpsest.dmslab.re.kr/v1/ready
```

Healthy responses are `200` with `status: ready` and `database`, `redis`,
`blob_store` checks all `ok`. Alert on HTTP 503, other non-200 responses,
connection/TLS failure or timeout. No token is required; responses are sanitized
and use `Cache-Control: no-store`. The shared asynchronous probe wait is two
seconds; it is not a kernel-I/O, shutdown or event-loop-starvation deadline.

The API-only Dockerfile healthcheck uses loopback port `8020`. Kolla overrides
the probe with `palimpsest_api_listen_address` and
`palimpsest_api_listen_port` (role default `18020`, recorded production override
`18021`). Both use a 5-second HTTP timeout, 30-second interval, 10-second
container-check timeout, three retries and 30-second start period. Export and
build-worker images do not inherit the API probe. HAProxy still expects status
200 and retains its existing timing defaults; applying the readiness path to
running shared loadbalancers requires separately scoped reconfiguration.

The canonical role starts containers with `state: started`; it has no existing
readiness-wait task. This change does not add a second deployment/wait mechanism
or equate successful container creation/reconfigure with readiness. Operators
must explicitly wait for container health and direct/public `/v1/ready` before
reopening traffic, then complete the stronger acceptance gates below. The
recorded 0.3.6 rollout separately observed container health and direct/public
readiness; neither replaces authenticated artifact or worker acceptance.


### Multi-controller Hub HA (0.3.7)

This source supports API and export-worker replicas on every approved controller.
It does **not** move recipe execution onto controllers or create extra build VMs:
the existing dedicated build worker keeps HTTPS-only access and private scratch.
Publication, storage provisioning and rollout require their own owner approval;
the dated 0.3.6 single-controller record below is not an HA deployment claim.

**Shared CAS is mandatory.** Put the intended API/export hosts in `[palimpsest]`
and explicitly configure `palimpsest_hub_storage_mode: shared`,
`palimpsest_hub_shared_path` (a pre-existing canonical absolute mountpoint),
`palimpsest_hub_shared_fstype` (`ceph`, `fuse.ceph` or `nfs4`) and
`palimpsest_hub_shared_source` (the exact actual `findmnt --json --mountpoint`
SOURCE). Keep the same container `palimpsest_hub_path` and SQL database everywhere.
The default `local` mode rejects a multi-host inventory before Docker mutation;
matching local volume names cannot substitute for shared storage.

Provision a dedicated least-privilege share/access identity outside this role.
Do not reuse another workload's share or broad backend key. Prepare numeric
UID/GID ownership for the pinned non-root image and a non-writable underlying
local mountpoint, then independently prove cross-controller byte visibility,
exclusive `flock`, atomic rename and file/directory `fsync`. Mount metadata and
readiness alone do not prove these properties, free capacity or runtime mount-loss
fencing. Keep the original local volume and writer-fenced paired backup intact.

The role never mounts a filesystem, creates the shared path or recursively
chowns it. It checks non-symlink canonical path and exact TARGET/FSTYPE/SOURCE
before bootstrap, again immediately before the bootstrap container, and before
each API/export writer start. Prepare shared ownership separately; the local-mode
volume-owner container is deliberately skipped in shared mode. Pull, stop and
destroy remain available while a shared mount is missing. Mount loss after the
last check is an operational failure, not a guaranteed race-free guard.

**Discover the Redis primary.** Kolla derives
`palimpsest_redis_sentinel_addresses` from its Valkey inventory/port and
`palimpsest_redis_sentinel_master` from the existing monitor name. These become
JSON `REDIS_SENTINEL_ADDRESSES` pairs and `REDIS_SENTINEL_MASTER` in API/export
containers. `REDIS_URL` retains the data-server username/password, database and
options, but its hostname is not a fallback. `palimpsest_redis_sentinel_password`
is a separate discovery credential; stock Kolla has no Sentinel client AUTH,
so its default is empty, never the Valkey master password. Do not reconfigure or
fault-inject the shared Valkey service to qualify this client.

Discovery/data socket waits default to two seconds in HA mode; URL overrides
must be finite and greater than zero, at most30seconds. `rediss://` enables
verified TLS for discovery and data with the URL's explicit TLS options.
Unavailable discovery/master fails closed. The next operation may reconnect
and discover a successor, but the client never replays an ambiguous write.
Redis asynchronous replication does not guarantee preservation of every token.
Standalone use requires empty Sentinel addresses/master/password. Hub requires
redis-py5.0.1 or newer for deterministic asynchronous connection cleanup.

**Cut over once, with all writers stopped.** Complete the existing protected
publication, original-requester baseline, all-writer drain, paired encrypted
SQL/CAS backup and isolated restore gates below. Copy the cold CAS into the
qualified share preserving numeric metadata and verify bytes before starting
new replicas. Bootstrap once through the new pinned API image. Use canonical
Kolla pull/reconfigure limited to the approved controller set, retaining
`--skip-tags haproxy`; use the packaged playbook separately for the unchanged
dedicated worker placement. Do not rerun Keystone/reader provisioning.

Changing active shared HAProxy requires separate narrowly scoped approval:
only Palimpsest backend membership/probes, all approved controller addresses,
`/v1/ready`, config validation and graceful reload. Do not reconfigure other
routes, Keepalived or ProxySQL. Before reopening require all replica readiness,
original-project authenticated upload/download byte equality, cross-replica
visibility, SQL ownership/fencing, API-service failover and sustained monitoring.
An idle worker is not a successful recipe execution or native qualification.

### Current production rollout procedure and gates

The latest recorded production release is **0.3.6**, deployed on 2026-10-17
from reviewed `v0.3.6` source `b8d0d49d587e0e86d36a6e1e99875930bba0fa2a`.
Its [publication and production receipts](testing.md#published-036-production-rollout)
record all three immutable image pins, writer-fenced paired SQL/CAS restore,
offline bootstrap, scoped Kolla pull/reconfigure, external readiness, original
requester CLI bytes and authenticated worker idle claims. Every Kolla action
retained `--skip-tags haproxy`; the running shared loadbalancers were not changed.
Publication and deployment remain separate owner decisions; these instructions
do not authorize another rollout or native qualification.

1. **Bind reviewed published bytes.** Complete the protected-dev PR/required
   exact-SHA CI gates and immutable release publication before installing a new
   operator wheel or pinning images. The canonical
   [Hub workflow](../.github/workflows/hub-docker.yml) builds API, export-worker
   and build-worker targets from repository-root context and
   `docker/hub/Dockerfile`; PR runs do not push. Repository release tags, not
   an independently installed Hub wheel version, determine image tags. Current
   publication is Linux amd64; local arm64 builds are not arm64 publication.
   Inspect each required manifest/revision against the same reviewed release
   commit and pin each `palimpsest_*_image_ref` to its immutable digest. A version
   default, mutable `dev`/`latest`, installed root wheel, or prior release image
   cannot contain unpublished working-tree changes.
2. **Preserve operator ownership and scope.** Record actual old image digests,
   container IDs/start times, configuration, secret inputs, numeric storage
   owners/modes and mounted paths. Preserve controller1 placement, ports
   `18021`/`8021`, the public HTTPS origin, worker key/hostname pins and
   `/etc/kolla/globals.d/99-palimpsest.yml` precedence over aggregate-owned
   `90-openstack-afterglow-globals.yml`. API/export need the same SQL and exact
   coherent CAS/locking view; identical host-local volume names are not shared
   storage. The remote build worker keeps private local scratch and HTTPS only.
3. **Fence all writers and prove recovery before schema cutover.** Close new
   ingress; stop/drain the remote build worker **while the API is still up**,
   settle any uncertain claim by server status and the preserved private journal,
   then drain/stop every old API/export/build/upload/GC writer and already-started
   blocking effect. Do not infer this from health, idle polling, lease expiry or
   a single container's exit. Capture paired SQL and CAS from one no-writers
   interval, plus private configuration and exact prior pins. Encrypt/restrict
   backups, record hashes, preserve numeric ownership and prove an isolated
   restore. Preserve unknown scratch/loops/jobs/Trusts; never replay them or
   delete volumes to force a clean start.
4. **Apply reviewed schema offline.** Run the new pinned API image's
   `palimpsest-hub-bootstrap` with private database/config inputs while every
   writer remains stopped.0.3.11 upgrades pre-publication image tables before
   dependent FKs: historical jobs receive `visibility=internal`, and build
   contexts use `(project_id,digest,created_by)` only when every original creator
   is proven. Unknown creators stop before DDL; no owner/OS/catalog image is
   invented. MariaDB DDL commits implicitly: recovery is paired SQL/CAS restore,
   not transaction rollback or a blind bootstrap replay. `reconfigure` does not
   bootstrap. `deploy` and `upgrade` do, without draining old writers; do not
   use either to apply schema with writers running.
   Migration into a separate empty initialized database is a distinct operation;
   it copies durable rows, not blob bytes or transient maintenance leases.
5. **Use the existing image-mode lifecycle.** After the approved operator wheel
   install and immutable pins, pull both placements. For the existing production
   placement, the controller path is:

   ```sh
   kolla-ansible pull -i /etc/kolla/multinode --tags palimpsest \
     --limit dms-controller1 --skip-tags haproxy
   kolla-ansible reconfigure -i /etc/kolla/multinode --tags palimpsest \
     --limit dms-controller1 --skip-tags haproxy
   ```
   A single-controller limit still needs facts for every inventory host used by
   HA Sentinel address rendering. Do not override
   `kolla_ansible_delegate_facts_hosts` with an empty list when the selected role
   resolves cross-controller `kolla_address` values. Retain standard fact
   delegation, or explicitly scope it to the exact reviewed Sentinel controller
   hosts; for the three-controller placement above:

   ```sh
   -e '{"kolla_ansible_delegate_facts_hosts":["dms-controller1","dms-controller2","dms-controller3"]}'
   ```

   This changes read-only setup delegation, not the single-controller apply
   limit. Verify the installed gather-facts play and unchanged Sentinel assertion
   in the **same** Ansible process; separately preloading facts into a render
   harness does not prove a limited reconfigure has them. Never disable Sentinel
   coherence checks or change network interfaces to hide missing host facts.

   A canonical reconfigure is not by itself a no-force-stop guarantee. The
   Palimpsest role uses `community.docker.docker_container`; when replacing a
   running image with no explicit stop timeout, its stop request permits Docker's
   finite default grace and subsequent SIGKILL. If the approved operation forbids
   forced running-process termination, first use a separately reviewed,
   exact-container ordinary stop with indefinite grace, verify its normal exit
   and prevent automatic restart, then let canonical Kolla perform replacement
   and start. Retain healthy peer APIs and immutable before/stopped/after records;
   an ambiguous stop is HOLD, never a second signal or forced removal. Changing
   the module's stop timeout may also persist a different container setting and
   is not an implicit permission to change the reviewed target configuration.

   Between pull and reconfigure, complete the offline schema gate above.
   The deployed aggregate does not target `palimpsest-build-worker`; use the
   [packaged worker playbook](#remote-build-worker-deployment-034-source-candidate)
   with `pull` then `reconfigure` for an existing worker (the recorded 0.3.5
   rollout used `pull` + `deploy`). Start only the new version; old recovery must
   not coexist with new live claims. Reconfigure includes precheck/config/start
   without rerunning Keystone/reader provisioning (`update_password: always`).
   Do not broaden controller limits, run global genconfig, or remove the
   historical HAProxy skip implicitly. Installing new role defaults alone does
   not update a running HAProxy: applying the revised internal/public probes
   through the separately owned aggregate/loadbalancer path needs its own scope
   approval and rendered-config/runtime evidence.
6. **Gate before reopening.** Require expected new container IDs, exact pinned
   images/revisions/versions, API container health, direct
   `http://<controller-address>:18021/v1/ready` and public verified-TLS
   `https://palimpsest.dmslab.re.kr/v1/ready` returning 200. Confirm actual SQL,
   Redis and CAS behavior, current original-requester authorization and CLI
   upload/download bytes, restored reads, restart persistence and worker
   claim/execution/cleanup separately. Health/readiness do not replace those
   acceptance gates. Compare the unrelated-container baseline. Rollback requires
   another all-writer stop, exact previous images/config and paired SQL/CAS
   restore, not older workers over new ownership state.

**Source-mode constraint:** `palimpsest_source_version` deliberately remains
`c4887f7806608e98f215abbd377d2eafe159ff76`; changing the image tag does not
advance it. Override only to the separately reviewed, published full commit
SHA. Source builds reject dirty or wrong-HEAD existing checkouts; use a separate
clean checkout rather than resetting operator work. Local image refs must use
`afterglow-local/palimpsest-hub-{api|worker|build-worker}:<12-hex-commit>`.
`pull` skips registry pulls in source mode and `reconfigure` does not build;
source builds occur in canonical `deploy`/`upgrade`, subject to the same offline
cutover gates. Never self-pin a dirty or not-yet-published release tree.


**Historical operations, 2026-10-13/14 (0.3.3, not current production):** canonical Kolla
deployment put API/export-worker 0.3.3 on `dms-controller1`. The observed immutable live refs were:

- API: `ghcr.io/openstack-afterglow/palimpsest-hub-api@sha256:cb5b32ef81f8db0380821146d50eed0f4eba9b26a4361a177fa0e1cef96ef979`
- Export worker: `ghcr.io/openstack-afterglow/palimpsest-hub-worker@sha256:99d6193e889c92b4512dece8cf2ce1c20c4372f1d2d64db301f1931a5bdd0af3`

Live token creation returned 201; `/v1/me` returned 200 with system-admin upload false under 0.3.3;
`POST /v1/builds` returned 503 `isolated build worker is not configured`.
Backups were empty-state logical SQL (14 tables, zero rows) and configuration
only, not writer-fenced CAS capture or isolated restore. The approved worker VM
`palimpsest-hub-build-worker-034` was created in `palimpsest-service` with
`cpu.2c_8g`, Ubuntu 24.04, a 40 GiB boot volume, no floating IP and SSH limited
to the operator. It has loop-control; verified-TLS Hub health returned 200
through explicit reachable IPs and GHCR/PyPI egress was observed. Its service
DNS lacks the Hub name. These are provisioning/connectivity observations, not
a deployed worker, completed build or native qualification.

### Historical 0.3.1 release and cutover record

The following pins and held-rollout record describe historical 0.3.1, not
current production or the released 0.3.5 integration. Their backup,
authority and recovery prerequisites remain applicable with the exceptions below.


The Hub 0.3.1 package registry and retained closed-transport pool recovery are
separate service code; update both reviewed Kolla API and worker image digests
to deploy it. A root wheel upgrade does not update running services.

The immutable release source is `1458db42a1449a25b664584d144d0a97086f8f6f`.
At that release, root/Hub/locks/modules/Kolla image tag were synchronized at
**0.3.1**. Published API/worker revisions matched that source; the observed
`0.3.1`, `v0.3.1`, `sha-1458db4` and `latest` tags resolved to these indexes:

- API: `ghcr.io/openstack-afterglow/palimpsest-hub-api@sha256:4ee1a42d14f4b0193877d1cd7d4f55187a987628097ec424eda2b0b7812d929a`
- Worker: `ghcr.io/openstack-afterglow/palimpsest-hub-worker@sha256:4564a89553132366f38fd23be2ee101262a4f99a9962afdae37a0975511814a6`

Both published images are **Linux amd64 only**. No arm64 publication or literal
`stable` alias exists in the observed release; `latest` is not a deployment pin.
The Dockerfile supports prior amd64/arm64 source builds, which do not establish
an arm64 release manifest. Runtime smoke executed the published amd64 digests
under cross-architecture Docker Desktop on arm64, not on a native amd64/KVM host.
See [qualification boundaries](testing.md#published-031-verification).

**The 0.3.1 rollout was held** in this record. For any new Kolla cutover, the operator must:

1. Preserve the previous **actual** API/worker digest pins, existing private
   Kolla secret/config inputs, mounts and service identities. Both images must
   come from the exact reviewed release ref. Source mode still defaults to
   `c4887f7806608e98f215abbd377d2eafe159ff76`, not this release; override it
   only with the separately reviewed `1458db42a1449a25b664584d144d0a97086f8f6f`. The source-build task rejects
   a dirty existing checkout or a different existing HEAD; prepare a separate
   clean checkout path rather than resetting an operator's checkout.
2. Stop new ingress and quiesce **all** API/export/build/upload/GC writers, then
   capture SQL and CAS from the same no-writers interval. Keep backup/restore
   evidence and verify an isolated restore before production cutover. Do not
   delete volumes, retained jobs, unknown guest state or Keystone Trusts.
3. For an ordinary database copy, prepare an empty destination with the
   reviewed release's ordinary `palimpsest-hub-bootstrap`. Keep the writer
   barrier closed on **both** endpoints. If either uses MariaDB, install the
   [independent native-copy probe](testing.md#ordinary-mariadb-copy-preflight)
   on the corresponding ordinary database using
   `palimpsest admin native schema install-copy-probe`. Provision the locked
   probe definer and separate migration-inspector login first. Use a private
   ordinary-database DDL connection with `PROCESS` visibility, routine/grant
   authority, and current barrier and drain proof. Full native SQL bootstrap
   is **not** required; the probe can prove that native state is absent.
   Reinstall older inspector procedures using the current v3 installer. For a
   new isolated destination that has only run the one-shot bootstrap and has
   no deployed writers, use the reviewed destination-only evidence described
   in the linked runbook. It cannot authorize a copy source.
   Before any MariaDB dry-run, supply both
   `PALIMPSEST_SOURCE_NATIVE_INSPECTOR_URL` and
   `PALIMPSEST_DESTINATION_NATIVE_INSPECTOR_URL` privately in the operator
   environment for a MariaDB-to-MariaDB copy. Each inspector must address its
   matching copy endpoint and ordinary database. For a mixed-backend copy,
   supply the inspector for the MariaDB endpoint only.
   Run `palimpsest-hub-migrate-data --source-url "$SOURCE_DATABASE_URL" \
   --destination-url "$DESTINATION_DATABASE_URL" --dry-run`, then the same
   command without `--dry-run` only after reviewing the verdict. The copy
   rejects a nonempty destination, any native data, and unreadable or partial
   native layouts before writes. Do not create placeholders or drop state to
   pass. The two ordinary copy URLs are command-line arguments; keep credentials
   out of shell history and diagnostic logs.
4. API and export worker must use the same SQL and exact absolute store path
   with a coherent filesystem/locking view. Default Docker named volumes are
   host-local: multi-host API/export placements do **not** become shared CAS
   merely because their SQL/volume names match. Supply reviewed shared storage
   or select one storage-owning placement. The 0.3.4 remote build worker instead
   uses HTTPS and private local scratch, never shared SQL/CAS/NFS. Preserve
   numeric owners/modes and allow for temporary double-sized finalization,
   bundle expansion and bounded worker scratch.
5. Supply trustee service-project credentials, the separate system-reader-only
   validator, nonempty exact protected user/project ID sets, current role graph,
   immutable namespace bindings and the trusted package HTTPS origin. Confirm
   actual Keystone Trust create/authenticate/impersonating-delete policy and
   finite least-role delegation (default member, 21600 seconds) with a real
   requester. Never add tenant grants or fall back to service tenant scoping.
   Pre-cutover undelegated queued exports fail `delegation_required`; requesters
   resubmit them. Existing manual tenant grants require a separate owner decision.
6. Align the separately owned Afterglow Kolla overlay and package-key gateway,
   then use its normal precheck/reconfigure path for API/export. The 0.3.4
   remote worker uses the separate Palimpsest-owned playbook below; the deployed
   Afterglow aggregate does not target its inventory group. Verify real
   SQL/Redis/auth/CLI bytes, cleanup, restart persistence and restored reads/
   writes before reopening ingress. Health 200 proves only liveness.

### Standard project-role cutover

Current source uses existing standard native project roles, not separately assigned
Palimpsest operation roles. Higher tiers include all lower-tier actions:

| Existing project role | Default project authority |
| --- | --- |
| `reader` | Query/list visible metadata, manifests, content/cache downloads, build/instance status; list/revoke only its own keys using its original Keystone token |
| `member` | Reader actions plus create/publish/upload/edit, own package-key issuance and revoke, build/export/instance admission and stop/delete of only its own consumers/exclusive boot volumes |
| `manager` | Member actions plus authorized project management and package/layer/export deletion; private creator and key-owner isolation still apply |
| Project `admin` | At least manager project authority; never system/cross-project authority from that assignment alone |

Canonical `project_*` roles require actual current Keystone core-role implications;
no local alias or token role claim is fabricated. Personal owner markers are not
an authority fallback. Original-issued-role, key-action, private-user and exact
project/owner ceilings still apply. Cancelling one's exact own upload remains part
of create/edit, including package keys within their stored write scope; this is not
project-wide deletion authority. Global catalogs and explicit logical-target
administration require fresh human `system:all` admin, not project manager/admin.

Do not provision service grades/leaves for this cutover. Existing native IDs,
assignments and valid native implication paths are preserved; only the separately
owned IAM retirement workflow may change old managed edges. Historical0.3.1
service-role requirements and earlier grant receipts are not current prerequisites.
The Kolla role still registers only the export trustee and separate system-reader
validator; it does not grant requester project authority or delete old roles.

Retain complete read-only role-directory/graph and effective-assignment access for
the validator, fresh original token/current owner intersection, and finite export
Trust roles (`member` by default; never `manager`, `admin` or `service`).
Renew subjects after an upgrade absent from their issued role ceiling.
No production IAM/config/deployment change is performed by this source migration.


## Package catalog

| Distribution | Install selector | Entrypoints | Purpose |
| --- | --- | --- | --- |
| `palimpsest-client` | repository root | `palimpsest` | Local artifact, build, registry, VM, Compose, store, and UI CLI |
| `palimpsest-client[kvm]` | repository root plus `kvm` extra | `palimpsest` | Local CLI plus `libvirt-python>=10.0.0` for libvirt backends |
| `palimpsest-client[cloud]` | reviewed working source plus `cloud` extra | `palimpsest build --executor nova`, `palimpsest cloud` | Native Nova orchestration using OpenStack SDK and YAML; project resources, writable build storage, GPU flavor and SSH trust remain explicit operator inputs |
| `palimpsest-hub` | `#subdirectory=hub` | `palimpsest-hub`, `palimpsest-hub-worker`, `palimpsest-hub-build-worker`, `palimpsest-hub-bootstrap`, `palimpsest-hub-migrate-data` | Standalone Hub API and web console, separate export/build workers, schema bootstrap, migration |

The distribution rename does not change the Python module `palimpsest_local`
or the `palimpsest` CLI.

The base Local distribution has no required Python runtime dependencies. The
Hub distribution is separate and installs FastAPI, Uvicorn, SQLAlchemy/asyncmy,
Redis, OpenStack SDK/Keystone, Pydantic, multipart, and rate-limit dependencies.
Use the same reviewed Git ref for Local and Hub to prevent source skew.

For the unreleased Nova workflow, install the current trusted checkout with `uv tool install --force --python 3.11 '.[cloud]'`. This adds `openstacksdk>=3.3,<5` and PyYAML only to the optional client environment. Controller authentication comes from the selected SDK cloud profile, is TLS-verified and is never embedded in guest cloud-init. Install the same reviewed wheel on the internal acquisition worker before running its `cloud registry-worker` command; a local client upgrade does not deploy a Hub API/worker or authorize host GPU changes. See [Nova workflows](cli/workflows.md#9-native-nova-builds-and-internal-layer-workers).

The root wheel also installs the `palimpsest` Kolla-Ansible role as shared data
under `share/kolla-ansible/ansible/roles/palimpsest`. It does not install
Kolla-Ansible, Ansible, Hub, or their runtime dependencies; deployments pin
Kolla-Ansible independently. The released role defaults to Hub image tag `0.3.1`,
while source builds bind to the configured reviewed checkout commit SHA. Both
published image digests above must be inspected and pinned for the deployment
host; source metadata alone does not establish runtime readiness.

The role's release matches the Hub 0.3.1 source. Operators deploying
the package registry or closed-connection fix must verify reviewed API/worker
image digests in Kolla globals; a Python update does not change running containers.

### Install the Kolla role from PyPI

In the existing operator project's dependency array, pin
`palimpsest-client==0.3.35` and remove only the `palimpsest-client` Git entry from
`[tool.uv.sources]`. Keep Kolla and the other packages' existing pins unchanged.
Normal release installation does not require GitHub access to Palimpsest and
does not enable a source-image build.

```sh
uv --directory /etc/kolla lock
uv --directory /etc/kolla sync --locked --inexact --no-install-project \
  --reinstall-package palimpsest-client
/etc/kolla/.venv/bin/palimpsest --version
```

Explicit package-only reinstall is necessary when replacing a Git installation
with the same PyPI version: a plain sync can only audit the old installation.
Verify the lock's PyPI wheel hash, installed role bytes and unchanged unrelated
package versions. This installs role data; it does not pull or restart the Hub.


On deploy and upgrade, single-host `local` mode prepares only the root of its
named Hub volume for the pinned image's runtime user; it does not recursively
change blob children. Multi-host placement requires qualified `shared` mode,
which checks the existing mount and skips ownership changes entirely.
Database bootstrap remains a single operation on the first host. See the
[shared-CAS preparation and rollout gates](#multi-controller-hub-ha-037).

For an operator-owned public Hub URL, configure the HTTPS origin and explicitly
enable public HAProxy exposure:

```yaml
palimpsest_public_endpoint_url: "https://palimpsest.dmslab.re.kr"
palimpsest_public_haproxy_enabled: true
```

The role derives `palimpsest_public_haproxy_fqdn` only from an exact HTTPS
hostname origin, with an optional single trailing slash. Ports (even `:443`),
paths, queries, fragments, credentials, whitespace and non-HTTPS URLs derive
an empty hostname and disable public routing, including in HAProxy-only plays.
The default `https://<kolla_external_fqdn>:8020` cannot claim the main host.
Explicit hostname overrides remain supported and must match the origin at
precheck; they do not implicitly enable exposure. DNS and Kolla external
TLS/certificate setup remain operator prerequisites. The internal VIP endpoint
and private listen port are unchanged.

With the corresponding updated Afterglow role, this explicit endpoint defaults
`afterglow_service_palimpsest_internal_url` and is emitted as
`[services] palimpsest_internal_url` in its generated configuration. A separate
trusted HTTPS transport URL can override the Afterglow variable. Unset/empty
values preserve detailed Afterglow operator TOML, not a catalog fallback.
`palimpsest_package_public_origin` is still a separate package-key gateway origin
(the Afterglow origin in the DMS Lab example), not the Hub routing URL. For
Hub-only rollout, follow the [current production procedure](#current-production-rollout-procedure-and-gates),
including controller1 limits and `--skip-tags haproxy`. Applying Afterglow or
shared load-balancer changes is a separate approval-gated operation, not part of
the Hub-only command. A correct HAProxy route does not install new package APIs;
verify Hub version and authenticated `/v1/projects/current` separately.

Repository tags label both
`ghcr.io/openstack-afterglow/palimpsest-hub-api` and
`ghcr.io/openstack-afterglow/palimpsest-hub-worker` with tags derived from
the repository tag, not from the Hub wheel version. The root
[`v0.2.3` release workflow](https://github.com/openstack-afterglow/palimpsest/actions/runs/36081630018)
completed artifact verification and native stage-1 KVM proof, published through
the `palimpsest-client` trusted publisher, and created the GitHub Release. The
separate [Hub image workflow](https://github.com/openstack-afterglow/palimpsest/actions/runs/36081630008)
published tagged API and worker images. A PR check, development prerelease,
or skipped KVM job alone cannot substitute for the root release gate; neither
published artifact proves an operator deployment.

## Supported hosts and runtime scope

| Host/runtime | Status | Package | Runtime boundary |
| --- | --- | --- | --- |
| macOS Apple Silicon with Lima/VZ | Supported default | `palimpsest-client` | Lima 2.1+; conventional cloud-image VMs |
| macOS Apple Silicon with QEMU/libvirt HVF | Experimental | `palimpsest-client[kvm]` | `qemu:///session`; conventional cloud-image VMs only |
| macOS Apple Silicon with Lima/krunkit | Experimental | `palimpsest-client` | Lima 2.1+, krunkit 1.2.1+; guest Vulkan GPU remoted to host Metal |
| Linux `x86_64` with libvirt/KVM | Supported | `palimpsest-client[kvm]` | `qemu:///system`; conventional cloud-image VMs and the narrower OCI-root runtime |
| Linux `aarch64` with libvirt/KVM | Supported | `palimpsest-client[kvm]` | `virt` + EFI; conventional cloud-image VMs |
| Linux `x86_64`/`amd64` OCI-root | Supported narrow runtime | `palimpsest-client[kvm]` | OCI content becomes guest `/`; Linux KVM and qualified runtime assets required |
| Remote KVM or multi-host scheduling | Unsupported | — | Local-host runtime only |

The conventional cloud-image path and OCI-root path have different root
semantics. A conventional VM boots its cloud image and mounts Palimpsest layers
under `/opt/layers/merged`. OCI-root materializes a Linux `amd64` OCI artifact,
switches the guest root, and runs the workload as PID 1. Portable package
installation is not native runtime qualification.

The branch PR's native stage-1 proof checks OCI-root guest `/` switching and
PID 1; it is not a conventional cloud-image VM boot. The serial-bound first
boot and cloud-init-disabled reboot readiness changes still lack a post-merge
native conventional-cloud boot/reboot check, even if the stage-1 gate passed.

## Install directly from GitHub

Install the default branch into an active Python 3.11+ environment with pip:

```sh
python3.12 -m pip install \
  "palimpsest-client @ git+https://github.com/openstack-afterglow/palimpsest"
palimpsest --version
```

For a standalone CLI, prefer a uv tool environment. This path does not inherit
an unrelated project's Python support range and can provision Python 3.11 on a
host whose system interpreter is older:

```sh
uv python install 3.11
uv tool install --python 3.11 \
  "palimpsest-client @ git+https://github.com/openstack-afterglow/palimpsest"
palimpsest --version
```

For a uv-managed application dependency, declare a compatible project range
when creating the project:

```sh
uv python install 3.11
uv init --bare --python 3.11
uv python pin 3.11
uv add "palimpsest-client @ git+https://github.com/openstack-afterglow/palimpsest"
uv run python -c "import importlib.metadata as m; print(m.version('palimpsest-client'))"
uv run palimpsest --version
```

uv resolves every version admitted by the application's `requires-python`
value. Merely pinning Python 3.11 does not make a project declaring
`requires-python = ">=3.10"` compatible: raise the project floor to 3.11 or use
the isolated tool path. Do not use the suggested `--frozen` escape hatch; it
skips locking/syncing and does not make the package runnable on Python 3.10. If
`uv init` created a local application that also owns the `palimpsest` command,
the `importlib.metadata` probe above is the authoritative installation check.

The root distribution's installed version is reported under `palimpsest-client`;
for a 0.2.3 install this probe prints `0.2.3`.

uv records the dependency as a Git source and locks its resolved commit. For a
reproducible pip or uv installation, pin a reviewed full 40-character SHA:

```sh
PALIMPSEST_REF="FULL_40_CHARACTER_COMMIT_SHA"
python3.12 -m pip install \
  "palimpsest-client @ git+https://github.com/openstack-afterglow/palimpsest@${PALIMPSEST_REF}"
uv add \
  "palimpsest-client @ git+https://github.com/openstack-afterglow/palimpsest@${PALIMPSEST_REF}"
```

A branch or tag can replace the SHA after `@`, but moving refs are not
reproducible. Review the commit before use. A VCS installation validates the
fetched Python project through the normal build backend; it is not a
signed-release or native-KVM claim.

### Add libvirt support

When host libraries and the approved Python dependency source are ready,
replace or upgrade the base installation with the `kvm` extra:

```sh
"$HOME/.venvs/palimpsest/bin/python" -m pip install --upgrade \
  "palimpsest-client[kvm] @ git+https://github.com/openstack-afterglow/palimpsest.git@${PALIMPSEST_REF}"
```

Building `libvirt-python` may require platform libvirt development headers. The
extra does not configure libvirt, QEMU, firmware, networks, permissions, or
`/dev/kvm`.

### Install the standalone Hub

Keep Hub in its own environment and pin it to the same ref:

```sh
python3.12 -m venv "$HOME/.venvs/palimpsest-hub"
"$HOME/.venvs/palimpsest-hub/bin/python" -m pip install --upgrade pip
"$HOME/.venvs/palimpsest-hub/bin/python" -m pip install \
  "palimpsest-hub @ git+https://github.com/openstack-afterglow/palimpsest.git@${PALIMPSEST_REF}#subdirectory=hub"

"$HOME/.venvs/palimpsest-hub/bin/python" -m pip show palimpsest-hub
```

Do not start `palimpsest-hub` merely as an installation check: it starts the
service and requires its database, Redis, blob path, and OpenStack settings.

For server-side builds, use the dedicated CPU-only service VM described below,
not a controller, API container or nested KVM host. The canonical worker image
installs the exact same-source root wheel in the Hub venv with `qemu-utils`,
`bubblewrap`, `squashfs-tools`, `util-linux`, `mount` and `e2fsprogs`; it needs no
Local `[kvm]` extra or libvirt. API/export still need SQL/Redis/Keystone, and
export needs the reader/protected-ID settings. None of those credentials or
the Hub CAS path is passed to the build VM. Integrated ownership bootstrap is described below.

### Remote build worker deployment (0.3.4 source candidate)

This heading preserves the original 0.3.4 introduction/link target; the same
private HTTPS execution boundary is retained by 0.3.5, with API SQL ownership
and offline additive schema rollout described above/below. The original
introduction is not current publication or native acceptance evidence.

Provision a dedicated Linux x86_64 CPU-only Nova VM in `palimpsest-service`.
The API admits x86_64 bases only and the executor requires the VM machine to
match the input architecture. Do not place it on a controller or an active CI
runner. Enable `enable_palimpsest_hub_build_worker: "yes"` only with a nonempty
`palimpsest-build-worker` inventory group disjoint from `control`, `controller`,
`controllers`, `compute` and `palimpsest`. API/export/bootstrap remain on
`palimpsest` hosts; metadata-first `palimpsest_service_catalog` and host-local
`palimpsest_local_services` prevent worker-only hosts from templating SQL,
Redis, Keystone, reader values or `palimpsest.conf`.

Set these nonsecret operator inputs in the approved Kolla configuration;
keep `palimpsest_build_worker_key` in private `passwords.yml`/Vault, not this
example. Use 32–4096 printable non-space ASCII characters, matching the API's
`SecretStr` constraint. Kolla supplies it to API
`PALIMPSEST_HUB_BUILD_WORKER_KEY` and creates the worker's root-owned 0600
regular file `{{ palimpsest_config_dir }}/build-worker.key`, mounted read-only
at `/run/palimpsest/build-worker.key`. The worker reads the key only from that
file, never an environment value, and disables dumpability before reading it.

```yaml
enable_palimpsest_hub_build_worker: "yes"
palimpsest_build_worker_hub_origin: "https://palimpsest.dmslab.re.kr"
palimpsest_build_worker_scratch_volume: palimpsest_build_worker_scratch
palimpsest_build_worker_scratch_path: /var/lib/palimpsest/build-worker
palimpsest_build_worker_work_path: "{{ palimpsest_build_worker_scratch_path }}"
palimpsest_build_worker_timeout_seconds: 3600
palimpsest_build_worker_max_blob_bytes: 107374182400
palimpsest_build_worker_cpus: 2
palimpsest_build_worker_memory: 6g
palimpsest_build_worker_pids_limit: 512
palimpsest_build_worker_etc_hosts: {}
```

Large images need a larger worker: a CUDA PyTorch import failed with 24 GiB of scratch and, on slow
network storage, at the 3600 s limit. It passed on a 4 vCPU/64 GiB VM with 50 GiB of scratch in RAM.
For that layout, stop the worker while its journal is idle, install `deploy/kolla/operator/palimpsest-build-ram`
to `/usr/local/sbin` and its three units from `deploy/kolla/operator/systemd` on the worker VM, copy the
idle journal directory to `/mnt/palimpsest-work/worker`, and create the scratch volume over it:
`docker volume create -d local -o type=none -o o=bind -o device=/mnt/palimpsest-work/worker NAME`.
Set `palimpsest_build_worker_memory`, `_cpus`, `_pids_limit` (at most 99g, 16, 8192) and
`palimpsest_image_scratch_bytes`. An idle journal survives a normal reboot; after a crash the worker
starts a new claim channel and a running job ends at its lease.

`palimpsest_build_worker_scratch_path` is the persistent volume's container mount;
`palimpsest_build_worker_work_path` selects the actual private journal directory
inside it and defaults to that mount. Preserve an already qualified subdirectory
explicitly, together with the original volume and mount. Before any worker apply,
compare the fully rendered volume/mount/`PALIMPSEST_HUB_BUILD_WORK_PATH` tuple to
the actual container; neither a fresh volume nor a legacy parent journal is a
replacement for the current identified cursor. Never clear uncertainty to deploy.

`palimpsest_build_worker_etc_hosts` optionally maps the exact origin hostname
to an operator-verified reachable IP **inside the worker container only** when
service DNS lacks it. TLS still verifies the configured origin name through
the system CA; do not replace the origin with an IP or disable verification.
Transport uses stdlib `http.client`, a fresh connection per request and no
proxy, redirect or retry. The watchdog bounds header/body stalls, **not DNS or
connection establishment**; hostname pinning addresses missing DNS but does
not turn establishment into a hard wall-clock deadline.

The service `palimpsest-hub-build-worker` runs container
`palimpsest_hub_build_worker` as root, privileged, with bridge networking and
`init: true` (worker is not PID 1). Its only mounts are the read-only key and
private scratch; there is no `/dev/kvm`, Docker socket, libvirt or Hub CAS
mount. Defaults bound it to 2 CPUs, 6g memory with equal `memory_swap`, and
512 PIDs. Size local disk separately: the 100 GiB blob ceiling is not a disk
quota and cannot fit on the observed 40 GiB VM boot disk. The privileged
**service VM is the kernel isolation boundary**. Bubblewrap isolates recipe
namespaces, not a hostile kernel; recipes remain system-admin-only.

The root wheel installs the Palimpsest-owned lifecycle playbook alongside
Kolla's `site.yml`. After operator pinning and API configuration, invoke the
canonical worker path (replace `<venv>` with the operator Kolla environment):

```sh
kolla-ansible deploy -i /etc/kolla/multinode \
  --playbook <venv>/share/kolla-ansible/ansible/palimpsest-build-worker.yml
```

The same playbook supports `pull`, `reconfigure`, `upgrade`, `stop` and
`destroy`; choose only the approved lifecycle action and preserve retained
scratch until recovery is settled. The deployed Afterglow aggregate at
`/etc/kolla/plugins/openstack-afterglow-v1.30.12/deploy/kolla/site.yml` only
targets `palimpsest`. It does **not yet target the worker group/image**;
aggregate integration is a separate Afterglow follow-up, not implemented here.

For durable operator pins, use the Palimpsest-owned final override
`/etc/kolla/globals.d/99-palimpsest.yml` (0640) for reviewed Hub image refs and
origin. The aggregate-owned regular file `90-openstack-afterglow-globals.yml`
was rewritten by a concurrent Afterglow/Drover rollout and reverted refs to
0.3.2. Canonical argument assembly was observed to load `99-palimpsest.yml`
last; that check did not execute a playbook. Preserve these precedence rules
when pinning a subsequently published candidate, not a mutable `latest` tag.

#### Claim, execution and operational recovery

The worker authenticates `/v1/build-worker/*` with
`X-Palimpsest-Build-Worker-Key` (constant-time comparison); claimed-job routes
also require `X-Palimpsest-Build-Lease`, a UUID nonce in existing `lease_owner`.
`POST /v1/build-worker/claim` returns 202 with job ID/name/lease, UTC deadline,
timeout, recipe/digest, base and parent-first layer descriptors with sizes,
and max output bytes, or 204 when idle.
An API-local flock plus SQL `FOR UPDATE` enforces one globally active build.
The fixed deadline is `started_at + API timeout`; expired attempts become
`error/worker_interrupted` and are never requeued/replayed. Claim revalidates
visibility, chain/base identity, positive sizes and total input bytes within
the max-blob ceiling. Serialized timestamps use UTC ISO offsets.

Exact claimed inputs are fetched through
`GET /v1/build-worker/builds/{id}/inputs/{digest}` with fresh visibility,
CAS rehash and deadline bounds. The direct executor
`python -I -m palimpsest_local.hub_builder <manifest> <worker_pid>` verifies
recipe/chain/digests before mounts. It rejects qcow2 external backing/data
files, converts qcow2 to raw, journals explicit read-only loop ownership and
requires exactly one ext4 root with `etc` and `usr/bin` (`ro,noload`). Private
sysfs-derived partition nodes stay under the job tree; no shared `/dev` writes
or udev. Read-only parent SquashFS lowers are child-first; writable upper/work
use bounded tmpfs; the upper root inherits the effective lower root's numeric
uid/gid, mode, timestamps and xattrs. RUN uses private mount/PID/IPC/UTS/network
namespaces without user remapping, only CHOWN/DAC_OVERRIDE/FOWNER/FSETID/
SETUID/SETGID capabilities, `no_new_privs`, clean PATH/HOME/LANG/LC_ALL,
closed FDs and umask 022. WORKDIR is created inside the sandbox; host root,
sockets and credentials are absent and output is discarded. No-follow
`CLEAN_TARGETS_V1` transient cleanup precedes zstd SquashFS creation bounded
by `RLIMIT_FSIZE = max_output_bytes`; deadline exit is 124.

Before output transfer, executor cleanup must succeed. `PUT
/v1/build-worker/builds/{id}/output` requires exact Content-Length and canonical
`X-Content-Digest`, private 0600 staging, SquashFS magic and SHA-256. Digest
locking lasts through SQL commit; the private layer belongs only to the
original project/creator. A matching repeat after completion returns the same
receipt within a finite transfer deadline; conflicts return 409. `POST
/v1/build-worker/builds/{id}/fail` accepts only `build_failed`, `build_timeout`
or `cleanup_failed` and never downgrades complete. Recipe text is limited to
1 MiB UTF-8 and JSON envelopes to 6 MiB + 64 KiB.

During planned Hub maintenance, stop/drain the remote build worker before
stopping the Hub API to avoid an uncertain claim.

Keep scratch private and persistent across restarts. Its `worker.lock` flock
and `worker.json` journal are recovery authority; do not remove either merely
to unblock polling. The current source retains an `idle` checkpoint containing
the worker's private channel and monotonic claim sequence; an idle journal is
not an uncertain job and must not be deleted to reset that sequence. Operator
disposition and automatic settlement depend on the recorded phase:

- Identified `claim_pending`: the API durably binds the channel, protocol and
  sequence to an empty outcome or an exact job/lease under the claim SQL mutex.
  Authenticated claim recovery settles that identity; it never blindly retries
  the original claim POST. Recovery also fences an unseen request so a delayed
  original POST cannot assign a new job afterward. This recovery endpoint can
  write the claim cursor and is **not a read-only diagnostic**. A recovered job
  retains the no-reexecution rule and is settled through its exact lease.
- Legacy `claim_pending` without durable request identity remains fail-closed:
  preserve its journal and establish an explicitly authorized disposition.
  Counts of current nonterminal rows or unexpired leases alone cannot prove
  that no claim occurred; compare attempt/lease/status fields against the
  pre-worker baseline. Never clear a journal merely to resume polling.
- `claimed` / `executing`: restart never re-executes a recorded job. Preserve
  the tree while the cleanup helper verifies exact process groups and loops;
  a parent-death fence and `builder.pid` / `helper-UUID.pid` records bind
  PID/PID namespace/start ticks/boot ID. Stale records matching the current helper PID are
  previous lifetimes, not authority to kill that helper.
- Image scratch requires non-CoW ext4 or XFS. `tmpfs` is refused before reservation
  with the private executor code `image_scratch_tmpfs_unsupported`; formatting
  there can release preallocated blocks. Image cleanup has a separate 600 s wall
  limit, up to 240 s for cgroup drain, and up to 300 s per exact loop detach.
  After a container restart, a new
  private cgroup root is not proof of cleanup: the executor needs evidence of a
  changed boot or an `ESTALE` lookup of the old worker-root inode on cgroup v2
  (global `CAP_DAC_READ_SEARCH`). A still-live or unverifiable old root, including
  a legacy ledger at an unbound nested delegation, requires operator disposition.
  Do not move worker processes between cgroups to make this check pass.
- Recipe `output_pending` and all `fail_pending` records settle through exact-
  lease status, not blind mutation replay. Image `output_pending` additionally
  uses a private authoritative publication receipt: bind the complete descriptor,
  rehash retained packed spans, skip exact committed digest/size stages and send
  only absent exact idempotent stages. Completion requires that same bound result
  and unchanged lease deadline. This never re-executes a build or extends an
  expired attempt. Deploy all API replicas before the compatible worker; pending
  descriptors stay hidden from public image-job results until completion.
- `terminal`: cleanup still must be established before deleting the job or
  claiming another. `preflight <worker_pid> <scratch_root>` and
  `cleanup <job_dir> <worker_pid>` are executor modes, not a license for broad
  host cleanup. Unverifiable cleanup halts and retains scratch. Preserve the
  journal and inspect exact owned processes/mounts/loops; never detach unknown
  loops, kill PID-only matches or erase the tree to manufacture recovery.

The identified-claim protocol requires the additive `palimpsest_worker_claims`
table and coordinated API/worker deployment. Bootstrap it only through an
explicit reviewed deployment after paired SQL/CAS backup and isolated restore;
preserve existing tables and legacy journals. Historical 0.3.5 recovery used
operator disposition, not this protocol, and is not current live qualification.
Record current-source tests, deployment and native workload proof separately.

### Hub API and worker logs

The API, Glance export worker, and separate build worker emit Hub-owned INFO
events by default. API events contain the HTTP method, **matched route
template** (or `<unmatched>`), status and elapsed milliseconds, not the URL.
Claimed export/build jobs emit start and terminal status; idle polling does not
emit a per-poll event. Set `PALIMPSEST_HUB_LOG_LEVEL=DEBUG` on the individual
process to opt in to bounded query presence/length and numeric job state/result
summaries. Other values retain INFO. DEBUG never includes query values, headers,
bearer/download tokens, SQL binds, recipe, disk bytes, paths, OpenStack payloads
or exception text. Hub disables Uvicorn's raw-target access logger at startup,
including when launched through the direct `uvicorn palimpsest_hub.main:app`
command. Do not enable third-party HTTP/SQL trace logging or an independent
server access logger that emits raw targets in production.

From 0.3.29 three kinds of swallowed failure are named in the log, without the
exception's message or traceback. An unhandled request failure (the fixed
`500`) adds an ERROR line `hub request failed method=… route=… request_id=…
cause=<exception class> site=<Hub module>:<function>:<line>` before the usual
`status=500` line; `site` is the innermost Hub frame, and for package routes
`request_id` equals the `X-Request-Id` the client received. `/v1/ready` adds a
WARNING `readiness probe failed check=<database|redis|blob_store> cause=…
site=…`, or `readiness probe timed out check=… timeout_seconds=2.0` once per
stuck probe. The export worker's `Session lifecycle pass failed`, `Image export
worker iteration failed`, `Export delegation cleanup failed` and `Export
maintenance failed` lines gain the same `cause=… site=…` fields. Nothing else
changed: answers the Hub builds on purpose, such as the 503 for an unreachable
Keystone or policy source, a delegation failure, or a failed export task, are
still logged without a cause. On 0.3.28 and earlier the request and readiness
lines do not exist and the worker lines carry no fields: a failed request
appears only as an INFO line with `status=5xx`, so count those lines
(`grep -c -E 'status=5[0-9][0-9]'`) rather than searching for `error` or
`Traceback`.

For image-build failures the worker retains one private owner-only
`last-image-failure.json` beside `worker.json`, after exact executor cleanup and
before deleting the disposable job tree. It contains the last64KiB from each
executor/BuildKit stream as base64 plus fixed category/errno metadata; final JSON
is limited to266240bytes. Treat these raw tool tails as potentially sensitive:
inspect only through approved operator access, never copy them into public API
errors, ordinary logs or reports. A later failure atomically replaces this one
artifact. It is not journal/claim authority; do not delete an uncertain journal
or adopt diagnostic staging to resume work. Executor stderr survives normal
failed-child finalization, not an arbitrary worker SIGKILL before the tail is
persisted. BuildKit uses a short socket in the existing per-executor private
`/run` tmpfs so persistent job path length cannot exceed its Unix-socket limit.

On a reused asyncmy connection whose uvloop TCP transport was already closed,
Hub marks the failed pool pre-ping as a disconnect and obtains a fresh connection
before the request's SQL operation. It does not retry transactions that lose
their connection after checkout; reconcile those requests before retrying.

### Historical KVM build-worker observations — 2026-09-24

The following dated probes used the superseded KVM executor, not the 0.3.4
remote worker. Their preflight, shared storage, guest sizing and libvirt
requirements are historical only and do not qualify the new direct executor.

2026-09-24 live proof on a dedicated Linux KVM host found two deployment
prerequisites that are not enforced by preflight and cause a `build_failed`
or `cleanup_failed` job with no further detail (the worker never logs
recipe/path content). First, the QEMU execution user must be able to access
the build worker's private job tree and overlay disk. The default QEMU user
could not access the worker-owned tree and guest creation failed with
`Permission denied`. In the live proof, QEMU and the worker ran as the same
dedicated unprivileged user; the QEMU group can differ from the worker's
primary group, and must retain `/dev/kvm` access. Second, keep
`PALIMPSEST_HUB_LOCAL_PATH` short: the guest control socket path is
`<PALIMPSEST_HUB_LOCAL_PATH>/builds/<build-uuid>/state/runs/builder-<id>/builder.sock`.
Linux `AF_UNIX` rejects socket paths that do not fit its 108-byte `sun_path`
(including the terminator); choose a short path such as `/srv/h` and account
for the actual builder ID length. The longer path used in the first live
attempt failed with `UNIX socket path ... too long`.

That probe ran API, worker, and QEMU under one UID and kept an administrator
credential copy in private staging; it did not verify production account or
credential separation. Sharing the UID was a probe-specific access choice,
not a production requirement.

Third, size the dedicated host above the builder guest's fixed 4096 MiB
(`src/palimpsest_local/build.py`) plus QEMU, Hub, database, Redis, and host
overhead. A separate Nova host with only 4,106,240,000 bytes of RAM passed
preflight and accepted a two-layer/two-RUN job, but QEMU could not allocate its
4,294,967,296-byte guest RAM; the job ended `build_failed` before boot. Do not
interpret a successful preflight or HTTP 202 as proof of guest execution.

A separately approved `cpu.2c_8g` Nova host (8,327,811,072 bytes visible in
the guest) subsequently completed one network-none two-layer/two-RUN build.
This qualifies that minimal host/configuration only, not a universal memory
minimum or production isolation. The exact job and cleanup evidence are in
[`development-handoff.md`](development-handoff.md).

The separately approved timeout/restart probe used a fresh 8GiB KVM host,
one private SQL/Redis/store, a 900-second build timeout, and two distinct
network-disabled guest recipes whose `RUN` commands printed a marker before
sleeping 1800 seconds. After observing each live guest and its marker, the
timeout case ended `error/build_failed` with no guest or scratch left; killing
only the recorded build worker main and starting a replacement ended the other
case `error/worker_interrupted` with the same cleanup boundary. The replacement
worker logged one interrupted build reconciled. These outcomes do not qualify
hard power loss, arbitrary recipes, production credential separation, or an
otherwise underprovisioned KVM host. Exact job IDs and cleanup evidence are in
[`development-handoff.md`](development-handoff.md).

## External prerequisites by feature

Python package installation deliberately does not install or mutate host tools.

### macOS Apple Silicon default runtime

- Lima 2.1 or newer with the VZ backend.
- Host virtualization permission and sufficient disk/memory.
- TCP publication only for Compose-shaped project ports.

The experimental libvirt/HVF backend additionally needs QEMU, libvirt,
`qemu:///session`, `hdiutil`, and the Local `[kvm]` extra. With Homebrew,
`brew install qemu libvirt pkgconf` supplies the host tools and the
`pkg-config` executable needed to build `libvirt-python`. Start the local
session daemon with `brew services start libvirt` if it is not already running.
In a source checkout, install and retain the optional binding when running uv:

```sh
uv sync --frozen --extra dev --extra kvm
virsh -c qemu:///session list --all
uv run --frozen --extra kvm palimpsest web --allow-control
```

Plain `uv run` can synchronize away an extra that was previously installed;
include `--extra kvm` for libvirt-backed commands, or use the prepared
`.venv/bin/palimpsest` directly. Verify the Python binding and session connection
in the same environment as the CLI, not just a separately installed `virsh`.
Select `--backend libvirt-hvf` explicitly for a conventional ARM64 cloud image.
Package installation or successful preflight alone does not prove a guest can
boot; Lima/VZ remains the macOS default. The latest handoff records separately
scoped live boot, SSH, console and measurement evidence.

### macOS Apple Silicon GPU acceleration via krunkit

- Lima 2.1 or newer with the `krunkit` driver (`limactl info | jq .vmTypesEx.krunkit`).
- Host `krunkit` 1.2.1 or newer (`brew tap slp/krun && brew install slp/krun/krunkit`).
- macOS 14 or newer on Apple Silicon (`arm64`).
- ARM64 Linux cloud image with Mesa Venus Vulkan support (e.g. Fedora with `slp/mesa-libkrun-vulkan` COPR).

Select `--backend lima-krunkit` explicitly. Default selection (`auto`) remains `lima-vz`. The krunkit driver exposes a paravirtualized `virtio-gpu` device, remoting guest Vulkan commands to host Metal. Direct Hypervisor.framework integration remains an optional alternative if libvirt is bypassed. This does not expose CUDA or the Apple Neural Engine to Linux guests.

### Linux conventional cloud-image runtime

- `/dev/kvm`, QEMU, libvirt, and access to `qemu:///system`.
- Architecture-appropriate EFI firmware and the libvirt `default` network.
- `qemu-img`, `cloud-localds`, SquashFS tools, OpenSSH, and filesystem tools.
- The Local `[kvm]` extra.

The installer does not grant group membership or create libvirt networks.
Linux Compose project port publication is currently rejected for the
conventional cloud-image path.

### Linux OCI-root runtime and registry acquisition

- Linux `x86_64`/`amd64`, KVM, system libvirt, and qualified kernel,
  initramfs/stage-1, packer, and domain-profile inputs.
- Skopeo 1.13 or newer on `PATH` for `palimpsest oci pull`; local OCI archive
  materialization does not require Skopeo.
- Only anonymous HTTPS `linux/amd64` registry acquisition is supported by the
  current `oci pull` contract.

OCI-root networking supports `nat`, `host-only`, and `none` under its explicit
per-VM network contract. This is separate from Compose project publication.

### Docker/OCI and Dockerfile builds

- An installed Docker CLI for OCI-profile `login`, `pull`, `push`, `tag` and Docker inventory/history/save/load/remove/passthrough. Native package push/pull do not use Docker's image store.
- An installed Docker credential helper and exact API-base/namespace `credHelpers` entry (or `credsStore`) for native login. Host-only Docker credentials, `auths` and plaintext fallback are not accepted. The native client also supports an ephemeral `PALIMPSEST_PACKAGE_KEY`, not a legacy Keystone token.
- A separately managed Buildx builder with an OCI exporter for Dockerfile builds. The default `docker` driver does not provide the required exporter.
- Every online build in default native cache mode requires a project-scoped key with both `cache:read` and `cache:write`; OCI output in that mode must pass `--cache-registry NATIVE_ALIAS --cache-package NAMESPACE/PACKAGE`, while native output defaults to its own profile/package. OCI output can instead use `--cache-mode local` with managed host cache and no Hub connection; this rejects native/external cache authorities and is not strict offline mode. CLI package publication additionally requires `packages:inventory` and `packages:write`, not content-download authority. Pull requires effective inventory plus `packages:read`.
- Strict offline Dockerfile builds require preloaded pinned inputs and a
  separately bootstrapped single-node `docker-container` builder using
  `--driver-opt network=none`.

Palimpsest validates the selected builder but does not create, reconfigure, or
grant access to Docker or BuildKit.

## Local CLI configuration

### State and configuration roots

The Local state root is resolved in this order:

1. `PALIMPSEST_STATE_HOME`.
2. `[storage].state_root` in
   `${XDG_CONFIG_HOME:-~/.config}/palimpsest/config.toml`.
3. An explicitly set `XDG_STATE_HOME`, with `/palimpsest` appended.
4. `~/.local/state/palimpsest` for ordinary Linux users and macOS; Linux root
   or the effective `palimpsest` account with home `/var/lib/palimpsest` uses
   `/var/lib/palimpsest`.

In this working source, `palimpsest store show` and `palimpsest store ls --kind
image` work for a normal user without state/log environment variables or Hub
credentials. Existing user state stays in place; explicit namespaces remain
authoritative and unsafe/corrupt state never triggers a fallback or migration.
`store show` reports the chosen state root and storage usage, not host readiness.

Linux normal-user journals use `logs/commands.jsonl` beneath the selected state
root and securely create only missing user-owned directories. Root/service
journals stay at `/var/log/palimpsest/commands.jsonl`, preprovisioned separately.
`PALIMPSEST_LOG_HOME` selects a pre-created absolute private directory on either
platform; Darwin otherwise keeps journaling disabled. Existing ownership/modes,
no-follow paths and corrupt records are never silently repaired. See the full
[storage/logging contract](linux-storage-logging.md).

Shell registration is also explicit: `palimpsest completion zsh --install`
(or `bash`/`fish`), then open a new interactive shell. See
[completion setup and preservation limits](../README.md#shell-completion).

### Hub client settings

Hub URL precedence is:

1. Global `--url HUB_URL` before the command.
2. `PALIMPSEST_URL`.
3. `url` or `[hub].url` in `config.toml`.

Legacy Hub artifact commands require the original project-scoped `PALIMPSEST_TOKEN`; keep it in approved secret handling, never `config.toml`, documentation, history or local state. Native package/cache profiles use their own HTTPS API base and package key, not `PALIMPSEST_URL`/`PALIMPSEST_TOKEN`. Package keys cannot queue privileged `/v1/builds`; those remain system-administrator operations. Legacy tokens cannot authorize BuildKit-cache writes.

```sh
export PALIMPSEST_URL="https://hub.example.invalid"
# Inject PALIMPSEST_TOKEN through the approved secret mechanism.
palimpsest image ls --limit 10
```

### Registry profiles and credentials

Profiles live at `${XDG_CONFIG_HOME:-~/.config}/palimpsest/registries.toml`, schema version 1, and contain no credentials. `registry add --protocol oci|palimpsest` defaults to OCI, as do old profiles with no protocol. For unqualified references, selection is `--registry`, `PALIMPSEST_REGISTRY`, then default. A fully qualified authority with no configured profile stays ordinary Docker/OCI, as before; this includes login/logout. A configured authority must map to one protocol, and an explicit `--registry` must match a qualified reference's authority. Strict offline builds never read this file.

Native profiles require `--api-base HTTPS_URL` on exactly the `endpoint` authority and optionally a one-component namespace. Native HTTPS verifies system trust plus absolute `--ca` files and refuses redirects; mirrors, plain HTTP, TLS-skip and Docker cache exporters are rejected. The helper entry is exactly `api_base.rstrip('/') + '/projects/' + namespace`; lookup checks that `credHelpers` entry then `credsStore`, never host-only entries or `auths`. Configure/install `docker-credential-HELPER` first. Native login verifies `/auth/me` before storing anything, uses the key's public UUID as `--username`, and accepts the secret only through stdin/prompt. Native `--namespace` selects the credential namespace. OCI profiles retain Docker's `DOCKER_CONFIG`/`~/.docker` credentials.

An ordinary member-or-above first registers the operator-bound namespace and then issues its own secret-once exact-package/action-bound key through the native control API. Key use retains current-owner and action attenuation and is attenuated again by every later role change. Follow the complete [registry flow](registries.md#native-authentication-build-and-transfer), including conditional `cloud.dmslab.re.kr/openstack-afterglow/test:v1` usage only after binding the alias to the actual immutable project UUID. Native `push --input`/`--manifest` and `pull --output` transfer verified OCI-layout archives without loading Docker; local typed receipts and frozen exports live under `state/package-references/` and `state/package-artifacts/`, separate from runtime-layer tags. These source paths and written tests are not deployment or executed acceptance evidence.

### Compose project identity

Compose project names resolve from `-p`, then `PALIMPSEST_PROJECT_NAME`, then
`COMPOSE_PROJECT_NAME`, then the model/default naming rule. Global Compose
options must precede the Compose subcommand.

## Hub service settings

Hub uses case-insensitive Pydantic environment settings with no custom prefix.
The required settings are:

| Environment setting | Meaning |
| --- | --- |
| `DATABASE_URL` | Async MySQL-compatible SQLAlchemy URL |
| `REDIS_URL` | Redis connection URL |
| `PALIMPSEST_HUB_LOCAL_PATH` | Hub-owned local blob/cache directory |
| `OS_AUTH_URL` | Keystone authentication endpoint |
| `OS_USERNAME` / `OS_PASSWORD` | Export Trust trustee identity. Deferred export authenticates only to its own service project and requester-created Trusts, never a tenant password scope. Human-admin exclusion independently resolves the configured domain/user to exact native IDs through the read-only validator; it never logs in as the trustee. |
| `OS_PROJECT_NAME` | The trustee's own service project |
| `OS_READER_USERNAME` / `OS_READER_PASSWORD` | Separate read-only Keystone validation identity. It must authenticate system-scoped (`all`) with `reader` and no `admin`, `manager` or `service` role. Missing/unavailable or elevated validator authority fails token validation with 503. |
| `PALIMPSEST_HUB_PACKAGE_FORBIDDEN_PROJECT_IDS` | JSON array of exact protected project IDs, for example `'["<project-id>"]'`. A comma-separated list does not parse. Empty policy disables ordinary member/key authority with 503; independently verified human system management supersedes these mixed protected-owner exclusions. |
| `PALIMPSEST_HUB_PACKAGE_FORBIDDEN_USER_IDS` | JSON array of exact protected administrator/service principal IDs, for example `'["<user-id>"]'`. Empty policy disables ordinary member/key authority with 503. Human system management independently excludes actual validator/trustee IDs and service/delegated authentication. |

Human administration and admin-issued bounded key use freshly read the native user's home-domain ID and selected project's domain ID, verify each exact domain resource and require explicit boolean enabled=true. Disabled native requester/project/home/target domains deny with 403; missing/malformed/unavailable metadata is 503. The reader additionally needs complete native domain get/list, configured-domain filtered user lookup, user-group membership and raw user/group exact-system assignments, alongside existing subject/role/graph reads. Configure `OS_USER_DOMAIN_NAME`/`OS_USERNAME` to one existing native trustee domain/user; missing, ambiguous or partial lookup fails closed. Original token or saved key-provenance domain names never skip configured-service ID exclusion after a domain rename. These are read-only prerequisites, not permission to change IAM or fall back to service-password authentication.

Optional settings and defaults:

| Environment setting | Default / constraint |
| --- | --- |
| `DATABASE_POOL_SIZE` | `10`, valid 1–100 |
| `DATABASE_MAX_OVERFLOW` | `20`, valid 0–100 |
| `DATABASE_CONNECT_TIMEOUT` | `10` seconds, valid 1–120 |
| `DATABASE_READ_TIMEOUT` | `30` seconds, valid 1–120; asyncmy handshake/response read limit, separate from TCP connection and pool checkout timeouts; applies to API, export worker and offline bootstrap |
| `DATABASE_POOL_TIMEOUT` | `30` seconds, valid 1–120 |
| `DATABASE_UNHEALTHY_SECONDS` | `30` seconds, valid 1–3600 |
| `PALIMPSEST_HUB_MAX_BLOB_BYTES` | `107374182400` bytes (100 GiB), minimum 1 |
| `PALIMPSEST_HUB_MAX_BUNDLE_EXPANDED_BYTES` | `107374182400` bytes (100 GiB), minimum 1; total expansion allowed for one imported bundle |
| `PALIMPSEST_HUB_STAGED_MAX_BYTES` | `214748364800` bytes (200 GiB), minimum 1; per user and project aggregate of staged-but-unregistered publication payloads (a digest used by an image of the same project and user is registered and does not count); overflow returns 413 `staged_payload_limit` |
| `PALIMPSEST_HUB_STAGED_TTL_SECONDS` | `86400`, minimum 60; unregistered staged payloads older than this are removed with their `image-stage` blob reference on the same user's next staging request and by export maintenance, so the bytes become collectable |
| `PALIMPSEST_HUB_MAX_BLOCKING_OPERATIONS` | `2`, valid 1–16; process-wide concurrent hash/copy/parse workers |
| `PALIMPSEST_HUB_BUILD_WORKER_KEY` | Empty: build admission returns 503 `isolated build worker is not configured`. For remote builds, `SecretStr` of 32–4096 printable non-space ASCII characters; provision privately and match the worker keyfile. |
| `PALIMPSEST_HUB_BUILD_TIMEOUT_SECONDS` | `3600`, valid 60–3600; fixes the claim deadline at `started_at + timeout`; expiry is terminal `worker_interrupted`, never replay. |
| `PALIMPSEST_HUB_PACKAGE_NAMESPACE_BINDINGS` | `{}`; JSON object mapping canonical namespace aliases to exact immutable Keystone project IDs, for example `'{"openstack-afterglow":"<project-uuid>"}'`. One configured alias per project; an existing SQL namespace is never rebound. |
| `PALIMPSEST_HUB_PACKAGE_PUBLIC_ORIGIN` | Empty. Trusted HTTPS origin in canonical lower-case host/port form, with no credentials, path, query or fragment; other forms are rejected at startup. It is never inferred from the request Host. If empty, no package authority is advertised, and every native push fails closed with `503 HUB_UNAVAILABLE` before its tag is published. |
| `PALIMPSEST_HUB_EXPORT_DELEGATED_ROLES` | `'["member"]'`; JSON array of the least global roles a deferred Glance export Trust delegates. Glance's default `download_image` policy requires `member`, even for images the project owns. The requester must currently hold each listed role in the target project. `admin`, `manager` and `service` are rejected at startup. |
| `PALIMPSEST_HUB_EXPORT_DELEGATION_TTL_SECONDS` | `21600`, valid 900–86400; finite Trust lifetime. A queued export not started within it fails `delegation_expired`. |
| `PALIMPSEST_HUB_SESSION_DELEGATED_ROLES` | `'["member"]'`; roles the per-instance Trust of a `lifecycle=dev` instance delegates so the worker can shelve it. The owner must currently hold each role; `admin`, `manager` and `service` are rejected at startup. Not rendered by the Kolla role: the default applies unless the API/worker environment is set another way. |
| `PALIMPSEST_HUB_SESSION_DELEGATION_TTL_SECONDS` | `604800` (7 days), valid 3600–2592000. The per-instance Trust is finite and is replaced only by the owner's own requests (`instance create`, `resume`, `renew`). An expired Trust means no auto-shelve (the instance keeps running), never a fallback credential. |
| `PALIMPSEST_HUB_SESSION_REPORT_INTERVAL_SECONDS` / `..._MAX_AGE_SECONDS` / `PALIMPSEST_HUB_SESSION_TICK_SECONDS` | `30` (10–120) guest report cadence; `120` (30–600) age after which a missing report is an unknown observation (never "no session"); `30` (5–300) worker pass interval. |
| `PALIMPSEST_HUB_ANONYMOUS_RATE_LIMIT_ENABLED` | `true`; anonymous `public` published-image reads are counted per client |
| `PALIMPSEST_HUB_ANONYMOUS_RATE_LIMIT_REQUESTS` | `120`, valid 1–100000 requests per window per client; excess is 429 with `Retry-After` |
| `PALIMPSEST_HUB_ANONYMOUS_RATE_LIMIT_WINDOW_SECONDS` | `60`, valid 1–3600; fixed window |
| `PALIMPSEST_HUB_ANONYMOUS_RATE_LIMIT_MAX_CLIENTS` | `10000`, valid 16–1000000; bounded per-process counter table, oldest window evicted first |
| `PALIMPSEST_HUB_IMAGE_KEY_MAX_ACTIVE_PER_USER` | `50`, valid 1–10000; unrevoked, unexpired `ppi_v1_` image keys one user may hold across projects (409 `image_key_limit`) |
| `OS_READER_USER_DOMAIN_NAME` | `Default`; domain of the separate validation identity |
| `OS_USER_DOMAIN_NAME` / `OS_PROJECT_DOMAIN_NAME` | `Default` |
| `OS_REGION_NAME` | `RegionOne` |
| `OS_INTERFACE` | `internal` |
| `SSL_VERIFY` | `true` |

`DATABASE_READ_TIMEOUT` limits each asyncmy wait for incoming protocol data,
including handshake/pre-ping/query responses; it is not an overall SQL transaction
deadline and does not bound a peer that continually supplies partial data. It
does not introduce retries. A response timeout after a mutation or COMMIT leaves
an uncertain outcome: preserve the original durable claim/publication receipt
and use its existing authoritative settlement, never assume rollback or replay.
The separate HTTPS-only build worker does not consume this database setting.

### Published images: anonymous reads, image keys and quotas (merge-worktree source)

These behaviours exist in the unreleased M2 merge source only; no deployment has
them.

- **Anonymous reads.** `public` published images are readable without any
  credential through `GET /v1/published-images`, `GET /v1/published-images/{id}`
  and `GET /v1/published-images/{id}/blobs/{digest}`. The anonymous projection
  omits `created_by`, `storage_binding` and `project_id`. A request with a
  present but invalid credential is 401, never served anonymously. Graph routes,
  `GET /v1/published-images/quota`, key management and all writes still require a
  credential. A public image's source-closure config blob, when published,
  exposes its environment values to anonymous readers.
- **Rate limit and proxies.** The limiter keys on uvicorn's resolved
  `request.client.host`: the TCP peer, or the `X-Forwarded-For` client only when
  uvicorn runs with `--proxy-headers` and the peer is in `FORWARDED_ALLOW_IPS`
  (uvicorn default `127.0.0.1`). The Hub never parses forwarding headers itself.
  Behind a proxy missing from that list, every anonymous caller shares the
  proxy's bucket. IPv4-mapped IPv6 counts as IPv4; other IPv6 addresses are
  grouped per /64. Counters are per API process, so the effective limit
  multiplies by processes and controllers. The Kolla role already renders
  `--proxy-headers` and now sets `FORWARDED_ALLOW_IPS` from
  `palimpsest_api_forwarded_allow_ips` (default `"127.0.0.1"`, unchanged
  behaviour); list the actual HAProxy source addresses there and never untrusted
  networks. The rate-limit and image-key settings above are not exposed as Kolla
  variables.
- **Image API keys.** `POST/GET /v1/image-keys` and `DELETE
  /v1/image-keys/{id}` accept only original human Keystone tokens. Keys carry
  `images:read` and/or `images:publish`, last 1–90 days and are bound to the
  issuing user and project; every use rechecks current membership. Package keys
  (`ppk_v1_`) are rejected by image routes.
- **Quotas.** Policies and tier assignments live in
  `palimpsest_hub_image_quota_policies` and `palimpsest_hub_image_quota_tiers`;
  the Hub inserts only missing seed rows, so administrator changes through
  `/v1/admin/image-quota/...` persist. Lowering a limit never deletes images.
  These tables, `palimpsest_image_keys` and `palimpsest_hub_image_source_blobs`
  are created by bootstrap and copied by `migrate.py`. A development database
  that already has quota tables without `max_source_bytes` is not upgraded in
  place (those tables never shipped).
- **Not verified here:** MySQL/MariaDB execution of the quota SQL, Kolla
  deployment and live Keystone.

### Remote build worker settings

`BuildWorkerSettings` is a separate environment contract; it does not consume
`DATABASE_URL`, `REDIS_URL`, `PALIMPSEST_HUB_LOCAL_PATH` or `OS_*` secrets.

| Environment setting | Default / constraint |
| --- | --- |
| `PALIMPSEST_HUB_URL` | Required verified HTTPS origin; no credentials, non-root path, query or fragment |
| `PALIMPSEST_HUB_BUILD_WORKER_KEY_FILE` | Required absolute owner-only 0600 regular file; the key is never read from an environment value |
| `PALIMPSEST_HUB_BUILD_WORK_PATH` | Required absolute private local scratch; persist journals and cleanup state across restart |
| `PALIMPSEST_HUB_BUILD_TIMEOUT_SECONDS` | `3600`, valid 60–3600 |
| `PALIMPSEST_HUB_MAX_BLOB_BYTES` | `107374182400` (100 GiB), minimum 1; align with API limits and actual scratch capacity |

### Original token and package-owner prerequisites

The `OS_USERNAME`/`OS_PASSWORD` service identity remains separate from the read-only validator. The validator authenticates itself with `system_scope="all"` and validates the **presented subject token** through Keystone's token-read API; it never exchanges that token for a new default-project token and never falls back to service/admin credentials. `X-Project-Id`, if supplied, is only an exact assertion against the original scope, not a re-scope request. Downstream caller-scoped OpenStack requests reuse the validated original token and catalog. A missing reader identity/policy response fails closed (503), invalid/expired tokens fail 401, and scope assertions fail 403.

Operator-owned Keystone policy must let this reader call token validation (`tokens.validate`), `users.get`, `projects.get`, native domain/group reads and complete role-assignment collections. Every native package-key use freshly checks enabled owner/project, current authority and declared key ceilings. Existing standard project manager authority permits bounded key issuance, not system administration; system-admin promotion, protected owners, service identities and reduced credentials retain their independent exclusions. Ordinary keys never acquire system authority, while explicitly issued human-admin keys retain issuer provenance and fresh system checks. Missing/incomplete metadata fails closed; package keys cannot gain project management/delete actions, key administration or OpenStack execution authority.

The separate human system-administrator gate resolves complete raw exact-`system:all` user and current-group grants through the trusted unique-global role-ID implication graph; project-oriented effective expansion may omit these grants and is not evidence of their absence. Qualify raw user/group reads and immediate revocation with the dedicated reader. Tenant administrative/service grades never substitute for native system authority. Original `X-Project-Id` asserts caller scope; separate `X-Target-Project-Id` selects a verified logical management target without exchanging/re-scoping the original token. See [current credential contracts](project-package-registry.md#3-identity-and-authorization).

**Historical legacy-publication policy (2026-10-14, before 0.3.10):** that
candidate treated a system administrator as an ordinary project publisher,
requiring current original-project membership and publication authority from
nonadministrative assignment roots. Preserve its dated qualification records;
do not apply that older rule as the current human-system management contract.
Current 0.3.10 additionally admits independently revalidated human system
administrators for policy-authorized target-bound publication without fabricated
target membership or service leaves. Original requester audit, native domain
enablement, delegated/service-identity vetoes and bounded key ceilings remain;
deferred Glance Trust-export admission retains its separate stricter boundary.

Keystone user/project IDs are exact bounded ASCII identifiers (up to 64 characters), including federated 64-hex user IDs. Do not parse them as UUIDs, case-fold or strip them. UUID formatting applies only to Hub-generated key/upload IDs. Protected sets and namespace binding values must preserve exact identity bytes. For a conventional project UUID, the conditional operator configuration is:

```text
PALIMPSEST_HUB_PACKAGE_FORBIDDEN_PROJECT_IDS='["<protected-project-id>"]'
PALIMPSEST_HUB_PACKAGE_FORBIDDEN_USER_IDS='["<protected-user-id>"]'
PALIMPSEST_HUB_PACKAGE_NAMESPACE_BINDINGS='{"openstack-afterglow":"<project-uuid>"}'
PALIMPSEST_HUB_PACKAGE_PUBLIC_ORIGIN=https://cloud.dmslab.re.kr
```

Replace each `<...>` marker with the operator-observed exact ID. A marker is not a display name, credential or authorization to change production. An ordinary member then registers the namespace for that original project. Without an alias, canonical lower-case 32-hex projects use `p-<project-id>`; other valid opaque IDs use `p-h-<56 hex characters of SHA-256(project-id)>`. Reserved deterministic names cannot bind another project. The SQL binding stays fixed even if configuration later changes. The native CLI reaches this Hub through the separate Afterglow key gateway at `https://cloud.dmslab.re.kr/api/v1/palimpsest/hub`; that gateway has not been deployed.

For federated owners, the reader must be able to see the owner's membership through a fresh effective role-assignment listing. That means a persistent direct user assignment or a currently persisted expiring group membership. [Keystone federation mapping combinations](https://docs.openstack.org/keystone/latest/admin/federation/mapping_combinations.html) distinguishes project mappings, which persist direct assignments, from group mappings, whose membership may be ephemeral. A user whose project role comes only from an ephemeral mapping group may not appear in that listing and then needs a persistent or direct assignment. A token-only ephemeral grant cannot stand in for fresh key-owner authority, because key use carries no caller Keystone token. If the cloud cannot expose that membership, key use fails closed. There is no automatic policy change or admin fallback, and no production mapping was changed here. This is an operator prerequisite, not a verified result.

These are operator prerequisites for a separately approved rollout, not a claim that Keystone policy, HTTPS origin, alias binding or package acceptance has been verified on the deployed service. The [2026-10-02 candidate checkpoint](development-handoff.md#candidate-integration--2026-10-02) records passed portable/Hub source gates and isolated HTTPS/BuildKit acceptance, with its identity/database limits.

The canonical Kolla role maps these inputs explicitly: `palimpsest_reader_user`, secret `palimpsest_reader_password` and `palimpsest_reader_user_domain_name` become `OS_READER_*`; `palimpsest_package_forbidden_project_ids` / `palimpsest_package_forbidden_user_ids` become the required protected JSON arrays; `palimpsest_package_namespace_bindings` becomes the alias map; and `palimpsest_package_public_origin` becomes the trusted HTTPS origin. The role precheck requires a separate reader username/password and both nonempty exact-ID protected sets. Secrets belong in approved private Kolla secret inputs, never globals/examples/logs. Rendering these settings is not evidence of Keystone policy or membership readiness.

Reader provisioning in the 0.3.4 source uses `openstack.cloud.identity_user` and `openstack.cloud.role_assignment` (`system: all`) **through `kolla_toolbox`**, following stock Kolla rather than requiring the operator host's collection. Inspect actual grants: `state: present` does not remove elevated assignments, and the validator rejects `admin`, `manager` or `service`. `update_password: always` resets the reader password whenever preconditions run. Observed 0.3.3 deployment failed to resolve `openstack.cloud.identity_user` on the operator host; its live cutover used the explicit bypass `-e palimpsest_run_preconditions=false`. That is a historical workaround, not the candidate provisioning contract or proof of current cloud policy.

### Deferred Glance export delegation

`POST /v1/image-exports` keeps the original-token admission: Glance visibility is checked with the presented token, and current native member-or-above `packages:write` authority comes from the validator. When the request needs new Glance work (not byte reuse), the Hub creates a Keystone Trust **with the requester's validated token**: trustor = requester, trustee = this service identity, project = the token's project, `impersonation=true`, only `PALIMPSEST_HUB_EXPORT_DELEGATED_ROLES`, and a finite expiry. Keystone's response must match exactly or the Trust is deleted and the request fails. The Hub stores the Trust ID, scope, roles and expiry in `palimpsest_image_export_delegations`. It never stores the requester's token or password. Keystone refuses trust creation from application-credential, OAuth1 and EC2 tokens. Application credentials are exempt only when the insecure `allow_insecure_application_credential_trust_escalation` option is set. Exports requested with such tokens fail `delegation_denied` (403); requesters need a password, OIDC or federated token.

Before Glance I/O, the export worker re-reads the requester's current enabled user/project, publish authority and delegated role through the validator. It then authenticates `v3.Password(user_id=<trustee>, password, trust_id=...)` without project selectors. It verifies the trust token's ID, trustor, trustee, impersonated user, project, roles (no wider than current implications of the delegated roles) and expiry. Revoked, expired, swapped or legacy (pre-cutover, undelegated) exports fail terminally with `authorization_revoked`, `authorization_unavailable`, `delegation_revoked`, `delegation_expired`, `delegation_scope_mismatch` or `delegation_required`. There is no fallback to the service password scoped to the tenant. A new export always uses the current requester's own Trust. An earlier creator's delegation is retired, never reused.

Each Trust has a durable cleanup state. A terminal job, soft deletion, exhausted attempts or an abandoned admission queues its Trust for deletion. The worker deletes it through its own impersonating trust token, retries with backoff and records `deleted`. Admission deletes an unbound Trust immediately with the requester token when it can. Cleanup failure never reruns an export. A Trust that currently cannot issue tokens (trustor disabled or delegated role removed) cannot be deleted by the Hub. Keystone keeps that Trust, and restoring the role or user before `expires_at` makes it usable again. The finite expiry is therefore the real bound. After expiry the Hub records the Trust as `expired`; it stays in Keystone until the operator runs `keystone-manage trust_flush`. Keystone policy must allow trustors to create and delete their own trusts (`identity:create_trust`, `identity:delete_trust` defaults) and must allow trust-scoped authentication. These are operator prerequisites. No deployed Trust flow has been verified.

Cleanup completion is fenced by the claim's `cleanup_attempts` generation as
well as Trust ID/state: a stale worker returning after its five-minute lease
cannot overwrite the newer claimant's cleanup/backoff state. Only an update
that still owns the claim counts as finished. Export soft-delete compares
stored database DATETIME leases after UTC normalization; an unexpired claim
still returns busy rather than being deleted. New tests define these boundaries
and actual Base-model migration of all five delegation states, exact opaque
trustor IDs, roles JSON and expiry/retry metadata. No final regression or live
policy verification was run during source preparation.


The canonical Kolla role renders `palimpsest_export_delegated_roles` (default `["member"]`) and `palimpsest_export_delegation_ttl_seconds` (default `21600`) into the API environment. Its precheck rejects empty or administrative role lists and lifetimes outside 900–86400 seconds. The export worker container receives the same `OS_READER_*` and protected-ID inputs as the API. The service user's Kolla registration remains limited to its own `palimpsest_service_project_name`, where it still holds the existing `admin` grant. Do not add it to tenant projects. Existing manual tenant grants are no longer used by the Hub; removing them, or reducing the service-project grant, is a separate operator-approved change.

### Hub service-local authorization policy

The standard-role cutover uses registered `oslo.policy` defaults plus a mandatory native core-role ceiling. Policy overrides may deny/narrow project actions but cannot grant reader writes, member management/delete/key administration, or core authority to a custom-only principal. Historical service-local-policy counts below belong to their dated source, not this unverified three-tier cutover.

The Hub reads this nonsecret section from `PALIMPSEST_CONFIG` (default `/etc/palimpsest/palimpsest.conf`), not the secret-bearing `/app/palimpsest.conf`:

```toml
[oslo_policy]
policy_file = "/etc/palimpsest/policy.yaml"
policy_dirs = []
```

`OSLO_POLICY_POLICY_FILE` and JSON-array `OSLO_POLICY_POLICY_DIRS` override the TOML fields. Configuration/path changes need process restart. Native oslo.policy reload checks changed YAML files/directories on subsequent requests; use atomic replacement with a changed mtime and a directory mount (not a single bind-mounted inode). Remove loaded overrides by writing `{}`, not deleting the file. Missing default YAML uses registered defaults; explicitly configured missing non-default paths, invalid YAML/document types, native parser diagnostics and undefined/cyclic rule references return 503. Corrected files recover subsequent requests, never stale allow.

An existing file must map nonempty string rule names to string checks. Quote `"@"`, `"!"` and `""` for native allow/deny/empty-string semantics. Null/boolean/list values and empty/nonmapping documents return 503. The Enforcer reload hook validates document types and observes the real parser's error/exception reports in the loading thread, restoring its logger in `finally`; it never implements a grammar or evaluator. Native malformed checks under `not`/`or` therefore cannot turn parser failure into allow. Both main-file and policy.d recovery were exercised; unchanged files are not reread per action.

The packaged `palimpsest_hub/policy.yaml.sample` lists the defaults. From `hub/`, regenerate through the standard `palimpsest` namespace:

```sh
uv run --frozen oslopolicy-sample-generator --config-file etc/palimpsest-policy-generator.conf
```

The standard sample generator comments default rules. Before installing a newly generated comment-only sample, uncomment the desired string rules or use `{}` for defaults; empty YAML documents are deliberately invalid. The shipped active sample is regression-checked against every registered default.

Kolla mounts `{{ palimpsest_config_dir }}/policy` read-only at `/etc/palimpsest` into API and export worker. Its directory is 0755, nonsecret TOML/YAML 0644. The role initializes `{}` only when absent, preserving operator YAML; set `palimpsest_policy_source` only for deliberate managed replacement. Policy variables render the separate policy-only TOML. Put policy.d files beneath the mount or supply an explicit mount. Keep API/worker policy identical. Canonical images and nonroot policy reads were locally exercised; Kolla rollout remains unperformed.
For this three-tier cutover, explicitly review and rebase any existing operator
YAML against the new 13-action sample before a separately approved rollout.
Preserve unrelated custom denies/conditions and backup the original file; do not
copy the new sample over existing policy or assume a client upgrade migrates it.
Kolla's initialize-only `force: false` behavior remains unchanged. Add deliberate
`packages:manage`/`packages:manage_own` and `keys:revoke`/`keys:revoke_own`
restrictions where appropriate. Replace stale operation-role requirements with
standard tiers without uplifting self-actions into foreign/private authority.

`policy.conf.j2` renders `{{ palimpsest_config_dir }}/policy/palimpsest.conf` as root:root 0644. Both services explicitly set `PALIMPSEST_CONFIG=/etc/palimpsest/palimpsest.conf`. Original `/app/palimpsest.conf` remains root:root 0640 and is never read by the default bridge. All four canonical API/worker architecture images were exercised as UID:GID1000:1000 against actual root-owned files: secret reads failed with PermissionError while policy-only TOML/YAML/policy.d enforcement succeeded, without runtime user/group overrides or relaxed secrets. The full root Kolla contract selection passed41; see linked receipts.

Because standard oslo.policy role matching is case-insensitive, trusted global role binding uniqueness is checked by casefold before policy evaluation. Actual role names remain unchanged. Distinct `custom_policy_writer` and `Custom_Policy_Writer` IDs cannot borrow one another's YAML authority; the native real-engine HTTP regression covers the collision.

Authenticated `GET /v1/policy/capabilities` returns `service: "palimpsest"` and sorted `actions`; old operation-role labels are removed. Reader actions are `packages:inventory`, `packages:read`, `cache:read`, `keys:list`, `keys:revoke_own`; member adds `packages:write`, `cache:write`, `packages:manage_own`, `keys:issue`, `keys:revoke`; manager adds `packages:delete`, `packages:manage`. The own actions require the original Keystone token and freshly verified exact creator/key ownership: reader can revoke only its own keys, and member can stop/delete only its own consumers and exclusive boot volumes. They never authorize another private creator's VM, package/layer/export deletion, API-key management by a bearer key, or foreign-project access. Creator-only upload cancellation retains its package/cache write action and exact session/key ownership. `system:manage` still requires fresh human-system proof. Even `@` cannot bypass these tiers or ownership/credential fences.

The following focused rerun commands cover actual loopback Uvicorn/Keystone SDK YAML reload, key ceilings and project/system constraints. The final complete Hub suite passed650 with two opt-in database skips; these subsets are not separately claimed as a final counted run:

```sh
# From hub/
uv run --frozen --extra dev pytest -q tests/test_auth.py -k 'standard_native or legacy_only or native_policy or policy_allow'
uv run --frozen --extra dev pytest -q tests/test_auth.py tests/test_packages.py tests/test_hub_api.py tests/test_builds.py tests/test_image_exports.py tests/test_export_delegation.py
```

The standalone registered-app Docker driver uses zero service edges, grade-only identities and a read-only operator policy mount. Both architectures were built and exercised with task-owned `palimpsest-policy-019qotth-{api,worker}` tags, passing185 HTTP checks each. These are reproducible disposable-only commands; use fresh tags/evidence directories for another run:

```sh
for ARCH in arm64 amd64; do
  docker buildx build --platform "linux/$ARCH" -f docker/hub/Dockerfile --target palimpsest-hub-api --load -t "palimpsest-policy-api:$ARCH" .
  docker buildx build --platform "linux/$ARCH" -f docker/hub/Dockerfile --target palimpsest-hub-worker --load -t "palimpsest-policy-worker:$ARCH" .
  python3 scripts/smoke_package_capabilities.py run --api-image "palimpsest-policy-api:$ARCH" --worker-image "palimpsest-policy-worker:$ARCH" --platform "linux/$ARCH" --evidence-dir "build/service-local-policy-$ARCH"
done
```

Each evidence directory must be new or empty. The driver retains its owned SQL/CAS evidence volumes and never contacts production; its SQLite/lifespan-off adapter is not canonical MariaDB/deployment proof. Historical image/HTTP counts are not results for the new policy engine.

For a separately authorized disposable deployed Hub, using its trusted HTTPS origin and original standard project human subject:

```sh
curl --fail-with-body --silent --show-error "$HUB/v1/policy/capabilities" -H "X-Auth-Token: $SUBJECT" -H "X-Project-Id: $PROJECT_ID"
curl --fail-with-body --silent --show-error "$HUB/v1/projects/current" -H "X-Auth-Token: $SUBJECT" -H "X-Project-Id: $PROJECT_ID"
```

In that disposable policy only, set `packages:write` and `keys:issue` to `"@"`: a reader must still be denied both. Deny `packages:inventory` with `!` for a member while retaining write: independently authorized publication need not require inventory. Deny `packages:write` and retain `cache:write`: a previously issued key must lose package publication without losing independently delegated cache action. Undelegated downloads, foreign package/namespace access and revoked membership must deny. A project member may admit a configured project build, but cannot claim its machine worker lease or read global admin catalogs. Replacing every registered rule with `!` yields empty current action arrays. Never edit production policy/IAM to run these probes without separate authorization.

### Deferred Glance export delegation

`POST /v1/image-exports` keeps the original-token admission: Glance visibility is checked with the presented token, and current native member-or-above `packages:write` authority comes from the validator. When the request needs new Glance work (not byte reuse), the Hub creates a Keystone Trust **with the requester's validated token**: trustor = requester, trustee = this service identity, project = the token's project, `impersonation=true`, only `PALIMPSEST_HUB_EXPORT_DELEGATED_ROLES`, and a finite expiry. Keystone's response must match exactly or the Trust is deleted and the request fails. The Hub stores the Trust ID, scope, roles and expiry in `palimpsest_image_export_delegations`. It never stores the requester's token or password. Keystone refuses trust creation from application-credential, OAuth1 and EC2 tokens. Application credentials are exempt only when the insecure `allow_insecure_application_credential_trust_escalation` option is set. Exports requested with such tokens fail `delegation_denied` (403); requesters need a password, OIDC or federated token.

Before Glance I/O, the export worker re-reads the requester's current enabled user/project, publish authority and delegated role through the validator. It then authenticates `v3.Password(user_id=<trustee>, password, trust_id=...)` without project selectors. It verifies the trust token's ID, trustor, trustee, impersonated user, project, roles (no wider than current implications of the delegated roles) and expiry. Revoked, expired, swapped or legacy (pre-cutover, undelegated) exports fail terminally with `authorization_revoked`, `authorization_unavailable`, `delegation_revoked`, `delegation_expired`, `delegation_scope_mismatch` or `delegation_required`. There is no fallback to the service password scoped to the tenant. A new export always uses the current requester's own Trust. An earlier creator's delegation is retired, never reused.

Each Trust has a durable cleanup state. A terminal job, soft deletion, exhausted attempts or an abandoned admission queues its Trust for deletion. The worker deletes it through its own impersonating trust token, retries with backoff and records `deleted`. Admission deletes an unbound Trust immediately with the requester token when it can. Cleanup failure never reruns an export. A Trust that currently cannot issue tokens (trustor disabled or delegated role removed) cannot be deleted by the Hub. Keystone keeps that Trust, and restoring the role or user before `expires_at` makes it usable again. The finite expiry is therefore the real bound. After expiry the Hub records the Trust as `expired`; it stays in Keystone until the operator runs `keystone-manage trust_flush`. Keystone policy must allow trustors to create and delete their own trusts (`identity:create_trust`, `identity:delete_trust` defaults) and must allow trust-scoped authentication. These are operator prerequisites. No deployed Trust flow has been verified.

The canonical Kolla role renders `palimpsest_export_delegated_roles` (default `["member"]`) and `palimpsest_export_delegation_ttl_seconds` (default `21600`) into the API environment. Its precheck rejects empty or administrative role lists and lifetimes outside 900–86400 seconds. The export worker container receives the same `OS_READER_*` and protected-ID inputs as the API. The service user's Kolla registration remains limited to its own `palimpsest_service_project_name`, where it still holds the existing `admin` grant. Do not add it to tenant projects. Existing manual tenant grants are no longer used by the Hub; removing them, or reducing the service-project grant, is a separate operator-approved change.

After injecting dependencies/secrets, stop new ingress and drain **every** old
API/export/build/upload/GC writer and its already-started blocking effects.
Capture SQL and CAS from the same no-writers interval and prove isolated restore.
Run reviewed `palimpsest-hub-bootstrap` offline: additive tables include
`palimpsest_worker_leases`; existing build tables gain nullable
`lease_expires_at`. No automatic owner backfill or legacy guest adoption occurs.
The build worker remains HTTPS-only in its dedicated VM, never on shared SQL/CAS.
Start only the new version; old recovery must not coexist with new live claims.
Data migration into an empty initialized destination copies durable rows and
references, not transient maintenance leases; blob copying remains separate.
Undelegated queued exports fail `delegation_required` and require requester
resubmission. Unknown/ambiguous build scratch is retained, never replayed.
Rollback requires all writers stopped, exact previous image/config pins and
paired SQL/CAS restore; do not roll older workers over new live ownership state.

For a version that enables stored layer compositions, run the reviewed Hub bootstrap before enabling that API. It creates `palimpsest_hub_composition_records` and `palimpsest_hub_composition_audit`, which depend on image origins and are copied by offline migration. Keep both ledgers with their image rows and CAS. Older binaries do not understand managed composition origins; do not remove their ledgers to make those binaries accept the publications. Metadata-only composition requires every lower to exist in the exact destination scope; bootstrap does not copy payloads between namespaces.

The `/app` web console uses the existing project-scoped `/v1/layers` and
resumable `/v1/uploads` endpoints, plus `POST /v1/builds`, `GET /v1/builds`,
and `GET /v1/builds/{id}`. A build request supplies `name`, full
`Palimpsestfile` text as `recipe`, `base_digest`, and optional ordered
`layer_digests`. The `FROM`/`LAYER` instructions must exactly match those
digests. Only a Keystone **system administrator** with a project-scoped token
can queue or inspect builds. Input visibility is checked on enqueue and again
when claimed; successful output appears as a private SquashFS layer under
`GET /v1/layers/{digest}/blob`. Raw recipes, user identities and worker paths
are not returned by the public build API. Recipes execute directly inside the
dedicated VM with private network namespaces, not per-build guest VMs. Queue
capacity remains four active jobs per project and six creations per hour. No
failed/interrupted attempt is automatically retried. Cleanup failures halt
the worker with private state retained; the journal phases and exact process/
loop recovery procedure above supersede the old guest-cleanup contract.

Uploads cap at four active sessions per project. Before creating a session,
24-hour-idle sessions for that project are removed under per-session locks;
interrupted PATCH bytes beyond the last acknowledged offset are discarded on
resume. The browser keeps the token in tab memory only; use HTTPS except on
localhost. Chromium streams large downloads directly to a chosen file; other
browsers support downloads up to 64 MiB in this console and can use the Hub
API/client for larger artifacts. Package installation or portable HTTP
contracts alone do not qualify the 0.3.4 direct executor; native qualification
is pending until the parent records it.

Lock waits never occupy a worker thread: each attempt is one non-blocking
`flock`, and a failed attempt sleeps on the event loop before retrying. Waiters
therefore cannot starve the current owner's unlock, its next lock, or its
filesystem worker, but acquisition order is not FIFO — per-project session and
build caps are what bound contention. Blob garbage collection skips a locked
blob instead of waiting for it. Cancellation while waiting for an upload or
project lock cannot retain its eventual file descriptor. A digest-verified
upload keeps an independent staging file until its layer registration commits:
retry the same PUT after a crash before commit using the acknowledged offset.
Concurrent registration of identical bytes and build queue capacity use
store-backed digest/project locks, so API replicas must share the same
filesystem view.

`PALIMPSEST_HUB_MAX_BLOB_BYTES` is a **per-blob** ceiling, not a per-project
or whole-store disk quota. `PALIMPSEST_HUB_MAX_BUNDLE_EXPANDED_BYTES` bounds
one bundle import's total expanded bytes; a bundle also refuses more than 4096
members and any member larger than the per-blob ceiling, and it stages and
verifies every blob before publishing any of them.
`PALIMPSEST_HUB_MAX_BLOCKING_OPERATIONS` bounds how many requests may occupy
hashing, copying, parsing, or fsync threads at once; raising it trades event
loop responsiveness and disk throughput for upload concurrency. A disconnected
client does not abort an in-flight worker, so its file lock is held until that
worker finishes. The canonical Kolla role exposes the three settings as
`palimpsest_hub_max_blob_bytes`, `palimpsest_hub_max_bundle_expanded_bytes`,
and `palimpsest_hub_max_blocking_operations`. Completed build rows and result
blobs have no
automatic retention/garbage-collection policy here; provision filesystem
capacity and operator monitoring separately before exposing uploads/builds.

During finalization, an unregistered upload and the promoted blob may briefly
consume twice that artifact's size. Include this peak in free-space planning.

## Administrator-owned Linux deployment

For a single-operator service host, keep installed code separate from mutable
state. Create an administrator-owned environment and install the same reviewed
VCS ref without invoking pip through `sudo` from an untrusted current directory:

```sh
cd /
sudo python3.12 -I -m venv /opt/palimpsest
sudo /opt/palimpsest/bin/python -I -m pip install \
  "palimpsest-client[kvm] @ git+https://github.com/openstack-afterglow/palimpsest.git@${PALIMPSEST_REF}"
```

Verify that the environment is administrator-owned and not writable by the
service identity. Package installation creates no account or state directory.
After reviewing the deployment identity, invoke the packaged provisioner as a
separate explicit operation:

```sh
cd /
sudo /opt/palimpsest/bin/python -I -m palimpsest_local.linux_install
```

It creates the no-login `palimpsest` account and owner-only (`0700`)
`/var/lib/palimpsest` and `/var/log/palimpsest` directories. Matching objects
are accepted; conflicts and symlinks are rejected. It does not recursively
change ownership, migrate/remove data, add privileged groups, configure KVM or
Docker, or write sudoers policy.

Run management commands with inherited root overrides removed:

```sh
sudo -H -u palimpsest env -u PALIMPSEST_STATE_HOME -u PALIMPSEST_LOG_HOME \
  -u XDG_STATE_HOME -u XDG_CONFIG_HOME \
  /opt/palimpsest/bin/python -I -m palimpsest_local.cli store show
```

## Isolated Hub candidate access and data safety

This is the **historical 2026-09-27 0.2.4 candidate** operator handoff, not the
current 0.3.4 deployment recipe or a claim that 0.2.4 was published. Its old
KVM/shared-store configuration does not apply to the remote build plane.
The private local workdir for that historical candidate is
`/Users/pieroot/.local/share/palimpsest-candidate-024/`; consult its nonsecret
`candidate-resources.json`, `artifact-receipt.json`, `reboot-receipt.json` and
the [dated evidence](development-handoff.md#격리-hub-후보-운영-인계--2026-09-27-production-미승격).
Do not paste its `api.env`, `build-worker.env`, `compose.env`, Keystone input,
SSH private key, or token into logs, tickets or commands. Root-owned candidate
configuration on the VM is `/etc/palimpsest-candidate/` (directory 0700,
files 0600). Its service state is `/srv/h` on the **separate mounted ext4 data
volume**, not the boot disk. API, export worker and bootstrap containers run
as UID/GID 2001 and mount `/srv/h:/srv/h`; the host KVM build worker is also
UID 2001. `/opt/palimpsest/local/bin/python` and
`/opt/palimpsest/hub/bin/python` are root-controlled interpreters. The candidate
uses `palimpsest-client 0.2.4` and Hub `0.2.1`, not the Kolla default Hub tag
`0.2.0` and not the already-published root `0.2.3`.

Candidate SSH config and alias are held in the private workdir. From an
authorized operator workstation, **after verifying the host key and access**:

```sh
WORKDIR="$HOME/.local/share/palimpsest-candidate-024"
ssh -F "$WORKDIR/ssh_config" -N -L 127.0.0.1:18020:127.0.0.1:8020 palimpsest-candidate-024
```

Leave that foreground process running for local `http://127.0.0.1:18020/app`
and `/v1` access; Ctrl-C closes only the tunnel. API port 8020 and SQL port
3306 are bound to **VM loopback**, Redis is not published, and local HTTP here
is inside the SSH forwarding boundary. Do not turn these into public listeners
or place tokens in URLs, command arguments, saved browser profiles or shell
history. Supply the project-scoped user token via the approved private input
path (browser tab memory or `PALIMPSEST_TOKEN` process environment), and the
CLI endpoint via `PALIMPSEST_URL=http://127.0.0.1:18020`; source Keystone
keys stay in protected input/env, never argv. Browser download links that
contain short-lived bearer tokens must not be shared or logged.

On the VM, service names are `palimpsest-candidate.service` (systemd oneshot
running `docker compose --env-file compose.env -f compose.yml up -d --wait
palimpsest-api palimpsest-worker` in `/etc/palimpsest-candidate`) and
`palimpsest-build-worker.service` (separate native KVM worker). Check active
units, mounted `/srv/h`, Compose bootstrap exit 0, API/export worker state,
MariaDB health, and the worker singleton before acting; use `docker compose
--env-file compose.env -f compose.yml ps` from that config directory without
printing resolved environment. `/v1/health` returning `{"status":"ok"}` is
**liveness only**, not SQL, Redis, auth, CAS, CLI or guest-build readiness.
The private `verify_readiness.py` documents stronger SQL `SELECT 1`, Redis
`PING`, UID/mount, loopback, disk and environment checks; inspect its scope,
do not output `/proc/*/environ`. The installed oneshot unit has **no
`ExecStop`**: stopping it alone leaves Compose containers running. Do not run
`docker compose down -v`; named/bind-mounted data must survive restart and
rollback.

### Consistent backup and isolated restore (procedure only; not executed)

These steps require an approved maintenance window and storage/SQL credentials;
there is **no** backup/restore proof in the candidate receipts. Restrict the
backup destination and transfer, encrypt it, record hashes and timestamps,
and test restoration on a separately isolated host before production use.

1. Verify `/srv/h` is the expected mounted data volume, not an empty mountpoint
   on the boot disk. Record source image IDs, package versions, current unit and
   container state, schema version, volume UUID and free space. Confirm **zero
   queued/building/exporting jobs and idle workers** (including any other
   writer, upload or garbage collector); do not merely trust `/v1/health`.
   Reject/defer new requests at the loopback/tunnel ingress, stop the native
   `palimpsest-build-worker.service` and stop API/export containers via Compose
   `stop` (not `down -v`). `systemctl stop palimpsest-candidate.service` is not
   a container stop. Recheck no writers remain and fail closed if a job or
   cleanup is ambiguous; never delete its private job tree.

   On the candidate host, once idleworker/no-new-ingress is established, the
   stop sequence is `sudo systemctl stop palimpsest-build-worker.service`,
   then, from `/etc/palimpsest-candidate`, `sudo docker compose --env-file
   compose.env -f compose.yml stop palimpsest-api palimpsest-worker`.
   Check the actual process/container states after each command; the still
   enabled units can restart services on reboot, so protect the maintenance
   window against an unexpected host restart. Do not stop MariaDB until after
   the logical dump (or before a deliberate cold full-volume snapshot).
2. With SQL still running and **no application writers**, take a
   transaction-consistent logical dump of the candidate `palimpsest` schema
   using credentials supplied by the protected Compose/container environment,
   **not** a password argument or saved shell history. Keep SQL credentials
   off stdout/stderr. Stop Redis cleanly after the workers are idle so its AOF
   is durable; copy mounted `/srv/h` (CAS blobs, metadata, private builds/
   uploads, Redis AOF/state) preserving numeric owners, permissions, symlinks
   and sparse files as appropriate, but **exclude `/srv/h/mysql` from this
   logical-dump restore set**. The SQL dump and CAS copy must span the **same
   no-writers interval**: a standalone SQL dump or live filesystem copy cannot
   prove referential consistency. `/srv/h/mysql` is MariaDB's live datadir and
   must not be copied as though it were a consistent cold snapshot. For a
   separate full-volume block snapshot, stop MariaDB and Redis cleanly first;
   restore that snapshot as a unit, not mixed with an unrelated SQL dump.
   Record dump/archive hashes, source volume identity and time, then verify no
   writer raced the snapshot.
3. On an isolated, empty replacement volume, restore the copied tree (without
   the old MariaDB datadir), preserving recorded numeric owners and exact modes.
   Hub CAS/build/upload files retain UID/GID 2001; Redis and database storage
   retain their own service identities, not a blanket recursive chown to 2001.
   Initialize a **new** MariaDB datadir/schema and import the matching SQL dump with credentials
   kept off argv/logs, and leave API/export/build workers stopped until SQL
   import and mounted CAS checks complete. Bring Redis up with its recovered
   AOF, check SQL and Redis, referenced blob digests and upload/job states,
   then start Compose API/export and the build-worker unit. If restoring a
   separately captured, consistently stopped whole-volume snapshot instead,
   do **not** import the logical dump on top of its MariaDB datadir; choose one
   database restore method. Inspect per-unit state, authenticated reads, blob
   digests and a disposable write/cleanup before reopening ingress. A health
   response alone does not certify restore. Retain the untouched backup and
   original volume until approval to retire.

For restart on the existing host after a verified backup, start the database
first if stopped; use `systemctl restart palimpsest-candidate.service` to
reissue its Compose `up` (a plain `start` of an already-active oneshot may do
nothing), then start the native build-worker unit. On reboot, the systemd
units require `/srv/h`; verify the mount and actual application readiness
again. Before any image rollback, record the **current candidate local** API
and worker image IDs in `artifact-receipt.json` and separately fetch the
**actual previous production immutable image digests** from production
deployment records. Those production previous digests are not in candidate
receipts and must never be guessed from candidate IDs, mutable tags or the
Kolla default. Retain volumes and SQL/CAS backup; switch both API and export
worker together only with schema compatibility reviewed, then verify the
restored path. No `down -v`, broad prune, destructive `install_host.py` rerun,
or production-ready claim follows from this candidate procedure.

## Upgrade and uninstall

Upgrade Local by reinstalling a newly reviewed SHA in the same environment:

```sh
PALIMPSEST_REF="NEW_FULL_40_CHARACTER_COMMIT_SHA"
"$HOME/.venvs/palimpsest/bin/python" -m pip install --upgrade \
  "palimpsest-client @ git+https://github.com/openstack-afterglow/palimpsest.git@${PALIMPSEST_REF}"
"$HOME/.venvs/palimpsest/bin/palimpsest" --version
```

Use the `[kvm]` selector again if that environment requires libvirt. Upgrade Hub
with the same ref and `#subdirectory=hub` selector only after its database and
worker compatibility have been reviewed.

```sh
"$HOME/.venvs/palimpsest/bin/python" -m pip uninstall palimpsest-client
"$HOME/.venvs/palimpsest-hub/bin/python" -m pip uninstall palimpsest-hub
```

Upgrading or removing Python code does not remove or migrate state, logs, VM
definitions, libvirt volumes, Docker data, BuildKit cache, or Lima disks. The
Linux provisioner has no uninstall mode; account and directory removal is an
explicit administrator operation.

## Contributor-only package build

Repository contributors can build the sdist/wheel and run the isolated package
smoke from a trusted checkout:

```sh
uv run python scripts/build_package.py --out-dir dist/package-0.3.1
```

This maintainer workflow is not the user installation path. Its local package
checks do not claim publication, signing, native KVM success, or arbitrary OCI
image compatibility.

See [platform compatibility](compatibility.md), [Linux storage and
logging](linux-storage-logging.md), [registry intake](registry-intake.md),
[Docker/OCI registry profiles](registries.md), [BuildKit workflow](buildkit-block-workflow.md),
and the [command workflows](cli/workflows.md) for operational details.

## SDK image/native integration: operator prerequisites

The prepared `0.3.32` Hub distribution declares the exact matching client dependency.
Checkout resolution uses `hub`'s explicit parent-path source; installed release
bytes must match the same immutable tag and reviewed image digests. Paired wheel
or local container checks do not establish production upgrade or native readiness.
The canonical Docker builder includes API native helpers, SSH/OpenSSL and
`ceph-common`; issuer provisioning and backend isolation remain operator gates.

New catalog, user-owned staging, membership/visibility and native-intent tables
are part of the0.3.11 schema. The reviewed offline bootstrap upgrades legacy
image-job visibility as `internal` and known context creators; other populated
ACL tables with missing owner/reuse facts require explicit reviewed mapping or
quarantine. `create_all` alone is not an upgrade and historical jobs are not
invented catalog images. Drain writers and prove paired SQL/CAS recovery first.

All new execution profiles and namespace mounts default to inactive/unset.
Manila publication requires the coherent settings
`PALIMPSEST_HUB_PUBLICATION_MANILA_SHARE_ID`, `_EXPORT`, `_ROOT`, `_FS_NAME`
and `_DATA_POOL` (the latter four share the same `PALIMPSEST_HUB_PUBLICATION_MANILA`
prefix). The root must be the exact pre-mounted CephFS export, not a descendant
or an ordinary directory. Kernel mount ID/device, export and explicit
`fs`/`mds_namespace` selection are checked. Private staging remains outside it.
Absence or mismatch never falls back to local storage for native execution.

The publisher needs layout-setting permission (`p`) inside the approved share
and write permission for its selected pool/namespaces. An ordinary Manila RW
credential must not be assumed sufficient. New scope directories receive layout
before payload creation; existing incompatible scope/file layouts are rejected,
not migrated or rewritten automatically.

Each `PALIMPSEST_HUB_NATIVE_PROFILES` entry carries only nonsecret metadata:

- original project/user, canonical `environment_id`, pinned
  `preparation_generation` and `credentials_generation`;
- share ID, literal export and publication root;
- optional exact `manifest_digest` (omit/null only for the explicit project-image
  CPU grant, not an implicit wildcard);
- `ceph_fs_name`, `ceph_data_pool` and dedicated `ceph_issuer_client`.

No Hub profile accepts an operator root, grant path, arbitrary credential
path or secret values. The standalone CLI retains private file-backed custody.

Issuer files must be bounded, owned, private, no-follow regular files outside the
exported payload tree. The manager rejects `client.admin`, bootstrap/default
service identities and ambient credential fallback. Operator provisioning of the
issuer's finite auth-command authority is separate from use of that authority:
API startup never installs keys, expands caps, rotates a cluster key or prepares
a native worker. Per-run keys allow only the selected MDS path and OSD namespace;
global `tag cephfs data=...` consumer caps are not used.

### Offline role actions and private files

Run the installed `palimpsest` role with an explicit `kolla_action` in an
operator play. Use stock Kolla inventory variables and protected passwords;
do not route an offline action through ordinary `deploy` or `upgrade`.
Use one linear batch containing every `palimpsest` host; `native_offline`
also needs every `loadbalancer` host. Keep `palimpsest_native_sql_enabled`
false. Block ingress and leave all writers fenced until the operation ends.
The guards check the local Docker daemon on every API controller, not only
the current host or Kolla's requested desired state. Remove any stopped
legacy container that still carries enabled native settings.

- Provide the same reviewed barrier record to each controller in a
  root-owned 0600 JSON file under a dedicated root-owned 0700 directory.
  Point `palimpsest_native_offline_receipt` at the local file and
  `palimpsest_native_offline_receipt_sha256` at its reviewed digest.
  The record includes sorted `controllers`, epoch seconds `expires_at`,
  `legacy_writers_excluded: true`, and `maintenance_barrier: true`.
  For `native_stage` it also records `no_bound_open_runs_or_effects: true`.
  Do not mint that assertion merely because API containers are stopped.
- `native_offline` sets up the separate database and accounts (or checks
  preconfigured equivalents) and renders the ProxySQL files. Provision the
  normal general database first. Use `palimpsest_native_db_toolbox_ca_path`
  for the verified CA bundle already present inside Kolla toolbox.
  `palimpsest_native_db_proxy_users_enabled` maps `palimpsest_native_api`,
  `palimpsest_native_admin` and `palimpsest_native_inspector` separately to
  the same TLS Galera writer hostgroup; none may share passwords.
  A legacy `palimpsest_database_shard` mapping is additive: reserved usernames
  use the role's canonical credentials and writer mapping, not override rows.
  Set `palimpsest_database_shard_id` explicitly if the target Hub shard is not
  the stock Kolla default. Named operators are rendered only from the verified
  named roster, never from that legacy mapping.
  The stock ProxySQL lifecycle loads those files in a separately approved step.
  Verify runtime TLS, writer-only routing and loaded privileges, not just
  rendered YAML. The locked outer, inner and probe definers have no frontend
  mapping. Install tables, exact routine/table grants, import and activation
  separately through native admin tools with private connection files.
  Never grant the general runtime login a native role or a DDL privilege.
- For HOLD release, reconciliation, held-cleanup authorization and journal-key
  rotation, use one accountable `palimpsest_native_op_<name>` login per operator.
  After native schema bootstrap creates `palimpsest_native_operator`, provision
  each login as a TLS-required MariaDB account at host `%`, grant **only**
  `palimpsest_native_operator` without admin option, and set it as the default
  role (`SET DEFAULT ROLE palimpsest_native_operator FOR 'palimpsest_native_op_<name>'@'%'`).
  Do not grant direct table or routine access or additional roles to the login.
  Add the matching `{user, password}` entries to
  `palimpsest_native_db_operator_users` in protected `passwords.yml`, with a
  unique password per identity. Keep the roster empty until native schema
  bootstrap completes. Rerun `native_offline` under the maintenance barrier.
  Before rendering routes, it requires each login's exact grant and default
  role, and the role's three grants (`reconcile_hold`, `authorize_cleanup`,
  `rotate_journal_key`) with no inherited role or grant option. All frontends
  must match the approved controller's roster and shard. Normal load-balancer
  actions verify the dedicated operator route files without changing them;
  add, remove or rotate operators only through the offline action.
  Apply via the stock ProxySQL lifecycle before using the private
  operator connection file. Never connect directly to a Galera node as a
  workaround or give operator credentials to a Hub container.
- `native_drain_probe` rechecks stopped controllers and emits short-lived
  `palimpsest.native-drain-probe.v1` proof to `palimpsest_native_drain_probe_path`
  on the first `palimpsest` inventory host. Set that path in its own root-owned
  0700 directory. Supply the root-owned 0600 proof and matching reviewed
  barrier to the explicit admin command; keep both private and the maintenance
  barrier closed. The observation does not hold a lock on future API starts.
- `native_stage` renders immutable input files in the pre-existing private
  controller-local `palimpsest_native_secrets_host_path`. It is 0700 with trusted
  root-owned ancestry; each file and directory belongs to API 1000:1000.
  Use the role's generation map `palimpsest_native_credentials_generation`
  keyed by profile. Put the Ceph minimal config, issuer keyring, worker SSH key,
  CA cert and CA key in `palimpsest_native_ceph_conf`,
  `palimpsest_native_issuer_keyring`, `palimpsest_native_worker_ssh_private_key`,
  `palimpsest_native_ca_cert` and `palimpsest_native_ca_key` in `passwords.yml`,
  each keyed by profile then generation. The independent
  `palimpsest_native_journal_key` is a key-ID map of 64 hex characters per
  key; `palimpsest_native_journal_active_key_id` selects the writer key.
  Supply the native API password and database trust anchor in
  `palimpsest_native_db_password` and `palimpsest_native_db_ca`.
  The API receives those files 0600 under `/run/palimpsest/native-secrets:ro`;
  no worker, bootstrap container or container environment receives the bytes.
  Stage `palimpsest_native_publisher_secret` only in the optional separate
  root-owned 0600 `palimpsest_native_publisher_secretfile`, never in the API bind.
- `native_prepare_material` runs on one separate
  `palimpsest_native_preparer_host` with its restricted passwords fragment.
  Never load the full controller `passwords.yml` in that play. Supply the
  worker `palimpsest_native_server_key` and `palimpsest_native_server_cert`,
  public `palimpsest_native_ca_cert`, and the exact generation map. The leaf
  has `palimpsest-bootstrap` and `127.0.0.1` SANs. The root-owned private
  `palimpsest_native_preparer_path` contains only `server.key`, `server.pem`
  and `ca.pem`. The offline CA administrator mints the leaf. The preparer
  never imports the API credentials or CA signing key. Install and read back
  the leaf on the pinned worker, then retire temporary staging copies.
  Use a dedicated preparation-worker SG with restricted SSH ingress and a
  fixed-IP tunnel to loopback mTLS; do not expose 9443 publicly.

Check trusted UTC and the installed leaf daily. CA validity is at most 30
days, worker leaf at most seven days, and both need at least 48 hours remaining
plus coverage for the particular allocation and cleanup window. Drain before
rotation. Preserve prior key eligibility for exact cleanup and restore;
do not replace mounted files under a running API or clear a HOLD to rotate.
Archive obsolete material only after proving no current or retained binding.

Use `palimpsest admin native rotate-journal-key` under the same all-controller
maintenance barrier. Initialize epoch 1 while custody is still `offline`, that
is after schema bootstrap and **before** the SQL history import
(`palimpsest admin native import`): the routine refuses the first key once the
import has moved custody to `importing`.
Specify the exact installation, expected epoch, reviewed Kolla key ID and
immutable receipt UUID.
Supply a named operator login and a separate read-only session-inspector input.
An active, retained, settling, or unresolved held run blocks rotation. The
receipt inventories old ciphertext bindings and cutoffs; it does not contain
key bytes. Keep eligible retired keys through the paired restore window. Stage
the committed new active key ID on every controller before starting the API.

### Profile binding, manifest binding and preparation rotation (0.3.41)

Each environment has one SQL profile binding. Native admission and the native
principal both read it. On a ledger activated before 0.3.41, add the binding
once, under the all-controller barrier, with
`palimpsest admin native schema upgrade-binding`. Pass the exact activation
qualification file and the `qualification_digest` recorded in the activation
receipt. The command seeds one row per environment from the activation profile
digests, reinstalls the admission, grant, manifest-binding and rotation
routines, and refuses a divergent replay.

A profile whose project is in `palimpsest_hub_package_forbidden_project_ids`
(for example the Hub service project that owns the publication share) can run
native work only for the exact enabled profile identity, and only after
`palimpsest admin native bind-manifest` has bound it to one image. That image
must be readable by the binding identity. The command needs:

- a drained environment;
- no selected eligible run grant;
- a named operator login;
- the reviewed current and new profile JSON. The two profiles may differ only
  in `manifest_digest`.

The receipt records the image row's visibility, project, owner and
storage-binding digest. Manifest-bound bindings refuse project-image
(`source_project_id`) grants.

Run grants must satisfy `max(expires_unix + 48 h, cleanup_expires_unix) <
min(leaf notAfter, CA notAfter)`, compared strictly, using the validity that
rotation records for the bound generation. Preparations imported before 0.3.41
have no validity evidence, so they must be rotated before any new run grant.
Cleanup-only grants (`actions == ["cleanup"]` with `cleanup_of_grant_id`) are
exempt, so expired-leaf recovery works in this order:

1. `reconcile-hold` with a terminal outcome.
2. If needed, `authorize-held-cleanup` with a cleanup-only grant.
3. Rotation.

Rotate a preparation generation (new CA, worker leaf and credential generation
for the same worker VM, port, address and host keys) while drained, in this
order:

1. Suspend or revoke the selected grant, and close its linked cleanup grants
   (or let them expire). Keep native admission disabled.
2. Run `palimpsest admin native preparation-evidence ENV --connection-file
   <admin>` and save the output privately (0600 under 0700 ancestry). Review
   its pins and `drained: true`.
3. Run `palimpsest admin native material --generation <new>
   --reuse-worker-ssh-key <enrolled worker key> --preparer-dir <dir> ...`. It
   creates a new CA (at most 30 days) and leaf (at most 7 days) and keeps the
   pinned worker SSH key.
4. Under the barrier, on the preparer host, run
   `palimpsest admin native rotate-worker-tls`. It:
   - rechecks the enrolled OpenStack worker identity;
   - connects only with the pinned host keys;
   - installs `ca.pem`, `server.pem` and `server.key` with the original
     ownership and modes;
   - restarts the worker service;
   - verifies the served chain fingerprints and validity;
   - writes private rotation evidence.
5. Under the barrier, run `palimpsest admin native rotate-preparation` with a
   named operator login, the reviewed rotation evidence digest and the new
   profile JSON. The new profile may change only `preparation_generation` and
   `credentials_generation`. The routine:
   - refuses open operations and effects;
   - refuses held, retained, creating, resuming and deleting rows;
   - refuses unproven error or deleted rows and open grants;
   - inserts the new preparation with `tls_validity`, updates the environment
     generation and the binding, and writes a receipt. Old rows stay for
     audit.
6. On every stopped controller, move the old
   `profiles/<alias>/<old credentials_generation>` directory out of the API
   bind into private custody. `native_stage` rejects unexpected generations.
   Then stage the new generation vars and profile.
7. Register and select a run grant that fits the new validity.
8. Enable native.

GPU work needs a new successful CPU canary in the new generation.

### Kolla-managed general database accounts (0.3.44)

With `use_preconfigured_databases: yes` the role does not create the database,
and before 0.3.44 it did not touch `palimpsest_kolla` or `palimpsest_bootstrap`
either. Set `palimpsest_database_manage_accounts: true` to let Kolla own those
two logins while the database itself stays preconfigured.

1. Give the role's admin login (`palimpsest_database_admin_user`, the shard
   root when ProxySQL is enabled) `CREATE USER ON *.*` and
   `SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, INDEX, REFERENCES ON
   <palimpsest_database_name>.* WITH GRANT OPTION`. The login authenticates
   with `database_password`, so this adds no new secret.
2. Set the new password in `passwords.yml`
   (`palimpsest_database_bootstrap_password` or `palimpsest_database_password`).
3. Run the role through an operator play over `hosts: palimpsest:loadbalancer`
   (from the Kolla Ansible directory with globals, `passwords.yml` and
   `globals.d` loaded) with `-e kolla_action=db_accounts`. Include the first
   palimpsest host and every loadbalancer; do not use the aggregate
   `site.yml`. Both passwords must match `^[A-Za-z0-9._~+=-]+$`. The action:
   - sets both passwords and their exact grants (other grants of these two
     logins are revoked). Any MariaDB failure stops the whole play before a
     frontend changes;
   - renders the Palimpsest ProxySQL users and rules files on every frontend
     (native service users and shard extras are re-rendered too; named-operator
     files stay guarded);
   - refuses a frontend whose running ProxySQL lacks either login row;
   - loads the users into the running ProxySQL and saves them, with no
     ProxySQL or Hub restart.

   Behind ProxySQL, ordinary `deploy` creates missing logins but never changes
   an existing password (`update_password: on_create`), so only `db_accounts`
   rotates. Without ProxySQL, `deploy` still rotates as before.
   If the play stops after MariaDB changed, fix the cause and rerun
   `db_accounts`; it is idempotent.
4. Verify that a login with the new password works through the VIP and the old
   one fails. Only the bootstrap container uses `palimpsest_bootstrap`, so its
   rotation has no service impact. Rotating `palimpsest_database_password` is
   different: from the ProxySQL load until the Hub reconfigure finishes, every
   new Hub database connection fails and only pooled sessions survive. Run the
   reconfigure immediately after it.

### Worker package rotation (0.3.43)

Every native run requires the `palimpsest_local` package archive hash
(`package_archive()`) of the Hub image that executes it to equal the bound
preparation's `source_package_sha256`. Grants carry the same value, and the run
checks it in `_grant` and again before every effect. A Hub image upgrade
therefore makes the bound preparation unusable until the worker runs the same
package. Rotate the worker package after every Hub image rollout that changes
`palimpsest_local`, before registering run grants for the new image.

A package rotation keeps the worker VM, TLS material, credential generation
and runtime script. It changes only `package_sha256` and
`source_package_sha256` in a new preparation generation. It needs the
environment-root worker layout (`<scratch>/native-<marker>`); a runtime script
change needs a fresh enrollment instead.

1. On a ledger installed before 0.3.43, under the barrier, run
   `palimpsest admin native schema upgrade-rotation`. It reinstalls the
   preparation-evidence and both rotation routines and refuses a ledger that is
   not active and bound.
2. Suspend or revoke the selected grant and close its linked cleanup grants.
3. Save and review `preparation-evidence` as for TLS rotation (`drained:
   true`).
4. Measure the reviewed package hash inside the new Hub image, for example
   `python3 -I -c 'from palimpsest_local.cloud_env import package_archive;
   print(package_archive()[1])'`.
5. Under the barrier, run `palimpsest admin native rotate-worker-package` from
   an installation of exactly that release, with `--package-sha256` set to the
   measured value. The command refuses a local package that differs from the
   reviewed value or from the prepared runtime script. It then:
   - rechecks the enrolled OpenStack worker identity;
   - connects only with the pinned host keys and enrolled key;
   - checks the service binding, the running service and the recorded TLS pins;
   - replaces the worker package with the predecessor-checked, journaled swap
     that keeps a verified prior copy under the environment directory;
   - confirms that the isolated interpreter imports the new package;
   - restarts the service and verifies that it serves the recorded leaf and
     still demands a client certificate;
   - writes private rotation evidence.

   A failure before the predecessor is renamed away leaves the service running
   unchanged. A failure after the rename leaves it stopped. Either way the
   journal `source-install-<new>.json` stays under the environment directory
   with `held_after` naming the step reached, and it blocks a retry. Review it,
   restore `source-before-<old>.prior/package` if the swap began, remove the
   journal and the `.palimpsest_local.after-<new>.stage` directory, start the
   unit, and only then retry. If the SSH call timed out after activation, no
   evidence was written; treat the worker as changed and use the same review.
6. Under the barrier, run `palimpsest admin native rotate-preparation` with the
   package rotation evidence and a new profile that changes only
   `preparation_generation`. The routine applies the TLS rotation drain rules,
   requires the same credential generation and TLS pins, and writes a
   `rotate-package` receipt.
7. Update `preparation_generation` in the staged profile vars; the credential
   generation directory stays in place.
8. Fetch `recovery-digests`, register and select a run grant whose
   `source_package_sha256` is the new package, then enable native.

### Automatic worker TLS rotation

The worker leaf lasts at most seven days, and the Hub ends each run grant about
49 hours before the leaf (`max(expires + 48 h, cleanup) < leaf notAfter`), so
a rotation is due every three to four days.
[`deploy/kolla/operator/native_tls_rotation.py`](../deploy/kolla/operator/native_tls_rotation.py)
(standard library only, run as the Kolla deployment user with passwordless
`sudo`) does it unattended:

- `auto` runs from `palimpsest-native-tls-auto.timer` every hour from 18:00
  to 21:00 UTC. Each run reads `preparation-evidence` (through a one-off API
  container on controller1) and the selected grant and writes
  `/var/lib/palimpsest-native-tls/status.json`. Once the grant has at most
  48 hours left it mints a fresh credential generation (`palimpsest admin
  native material --reuse-worker-ssh-key`, chain and SSH key checked; a
  leaf's seven days start at mint time) and runs `window`. With four runs a
  night the first rotation attempt comes at least 27 hours before the grant
  ends, leaving another night for retries. A run defers, changing nothing,
  while another `kolla-ansible` runs, a native run holds the environment, or
  the window preflight refuses. If a window fails it writes
  `/var/lib/palimpsest-native-tls/window-failed`; every later run then exits 2
  without retrying until a person reviews the log and removes that file. A
  run also exits 2 when the active leaf or CA has less than 96 hours left or
  the selected grant less than 24 hours.
- `window --credential-generation G --preparation-generation P` is the offline
  rotation, from `auto` or an operator. It refuses to start while another
  `kolla-ansible` runs, the environment is not `ready`, or the prepared
  material, reviewed profile, selected grant file or scoped `clouds.yaml` is
  missing. It then performs the procedure above in order: suspend the selected
  grant; stop the build worker (any later API restart, including the next
  controller reconfigure, makes a running build worker halt on an uncertain
  claim); disable native and reconfigure the controllers; stop the API,
  close Hub database sessions, take the paired dump and write the barrier;
  drain probe; `preparation-evidence` (must be drained); `rotate-worker-tls`;
  derive the profile (only the two generation fields change);
  `rotate-preparation`; archive the old staged generation, add the new one to
  `passwords.yml` and switch the vars; `native_stage`; enable native;
  reconfigure the controllers and the build worker; and register and select
  the next grant (the selected grant's limits, the new preparation generation
  and the latest expiry that satisfies the leaf rule). It refuses to register a
  grant while recovery digests list open runs. If a step fails it re-applies
  native disabled, reconfigures and starts the API, worker and build worker,
  and exits 1. The Hub API is down for about three minutes. `--dry-run` runs
  only the preflight.
- `prepare` is the manual report-and-mint command; it mints only once the
  active leaf has at most 120 hours left.

All three take one lock, so they never overlap. Logs are in
`/var/log/palimpsest-native-tls/`.

`rotate-worker-tls` checks the worker's OpenStack identity with a scoped cloud
named `plm-native-worker` in `/root/plm-rot/clouds/clouds.yaml` (root, 0600).
Use an application credential of the worker project's identity, not a user
password; it needs that project's `member` role. Renew it before it expires.

Install on the deployment host:

```bash
sudo install -D -m 0755 deploy/kolla/operator/native_tls_rotation.py /usr/local/libexec/palimpsest/native_tls_rotation.py
sudo install -m 0644 deploy/kolla/operator/systemd/palimpsest-native-tls-auto.* /etc/systemd/system/
sudo install -m 0644 deploy/kolla/operator/plm-native-action.yml /etc/kolla/.venv/share/kolla-ansible/ansible/
sudo install -d -m 0700 /root/plm-rot/clouds   # then place clouds.yaml there, mode 0600
sudo systemctl daemon-reload && sudo systemctl enable --now palimpsest-native-tls-auto.timer
```

Paths and thresholds default to the DMS Lab layout; pass `--config FILE` (JSON
with the `Config` field names) for another deployment.

### Controller-scoped persistent receipt spool

The API alone receives `/var/lib/palimpsest/native-evidence:rw` from
`palimpsest_native_evidence_host_path`. Keep it outside the publication share,
original CAS, Hub storage, legacy tree and static credentials. No tmpfs,
container layer, host-local exception or shared controller identity is allowed.
Each controller has one of:

- A kernel CephFS subvolume with its own client, exact MDS path and matching
  OSD namespace in a **dedicated** receipt pool backed by dm-crypt OSDs.
  Do not use a broad `manila_data` tag cap.
- An exclusive-lock kernel Ceph RBD image named for that controller, with
  image-limited CephX authority and one LUKS mapping with ext4 or XFS.
  Operator-managed mapping/unlock must precede the mount unit.

`native_storage_config` renders the host-only 0600
`palimpsest_native_evidence_cephx_secretfile` from
`palimpsest_native_evidence_cephx_secret[controller]` and the systemd mount
unit and Docker dependency. It neither creates Ceph credentials nor mounts,
unlocks, restarts or provisions anything. Use
`palimpsest_native_evidence_mount_type` for the expected filesystem,
`palimpsest_native_evidence_mount_what` for systemd's stable source, and
`palimpsest_native_evidence_mount_source` and
`palimpsest_native_evidence_mount_root` for the exact kernel mountinfo values.
Separately approve and establish the mount before staging. The mounted
directory must be API-owned 0700 with trusted no-symlink ancestry.

Keep the storage operator's evidence at
`palimpsest_native_evidence_encryption_receipt` with the reviewed
`palimpsest_native_evidence_encryption_sha256`. Store the root-owned 0600 JSON
under its own root-owned 0700 directory. Include `controller`, `mount_path`,
`mount_source`, `mount_root`, `cephx_entity`
(`client.palimpsest-native-evidence-<controller>`), `cephx_secretfile`,
`other_controllers_denied: true`, `dedicated_pool: true`, and epoch seconds
`expires_at`. For `backing: cephfs`, include `encryption: osd-dmcrypt`,
`cephfs_pool`, `cephfs_namespace` (`palimpsest-native-evidence-<controller>`)
and `cephfs_path`. For `backing: ceph-rbd`, include `encryption: rbd-luks`,
`rbd_pool`, `rbd_image` and `rbd_exclusive_lock: true`. Back the assertions
with actual storage-side cap, isolation and encryption receipts. A local
mount check cannot prove the cluster-wide policy. Prechecks probe exclusive
file creation and file/directory `fsync` on the real mount with API ownership.
Kolla stages the exact mount identity in `evidence/mount.json`; a remap with
changed device identity requires fresh verification and offline staging.

Receipt dispatch depends on Ceph availability and bounded space; no spool
means no new provider effects. Container replacement must preserve the evidence
bind and existing receipts. Treat receipt files as non-authoritative; they
cannot retry an effect or release HOLD. An accountable operator can reconcile
and release HOLD only with exact terminal provider/actor evidence and an
audited SQL receipt. Retain the evidence for at least 90 days; preserve unresolved
evidence longer. No automated purge on deploy or restart.

Run `palimpsest admin native recovery-digests` to obtain the exact
`sql-recovery-v1` proof for a new immutable approval. Do not copy standalone
recovery hashes into a SQL grant. A linked cleanup-only grant targets the
original grant ID and cannot authorize allocation or be selected as default.
If multiple linked grants are live and the original cleanup window elapsed,
ordinary DELETE refuses the ambiguous choice.

When a run remains held, first run `palimpsest admin native reconcile-hold`
under a named operator login. Supply the original operation and fence, exact
executor termination and provider readback evidence, and receipt bytes from the
verified originating controller mount when the plan cites its spool. Partial
reconciliation leaves HOLD unchanged. For exact resources confirmed present,
use `palimpsest admin native authorize-held-cleanup` with the reconciliation
receipt and exact original or linked cleanup grant. Include reviewed worker
enrollment/carrier evidence when those actions are needed. This command makes
no provider calls. The original caller's fresh DELETE can then take a new
one-shot cleanup fence; no cleanup starts automatically or replays allocation.

Before enabling this path, qualify: actual scope directory/file layouts,
cross-scope path **and raw RADOS** read denial, provider-side write denial,
actual-root identity and workload output, then exact VM/boot/port/carrier-image
absence and Ceph auth absence. Auth removal alone does not establish immediate
session eviction. Finish and clean each test consumer before the next; no old
spent grant, retained VM or historical success provides a new allowance.

The Kolla/container path, dedicated issuer setup, new cloud resources and native
proof still require explicit final-source/resource approval. Current local
source/package checks are not deployment or live multi-tenant isolation proof.

Namespace-qualified **new** consumer keys do not revoke existing broad keys.
Before activation, the operator must qualify the filesystem/data pool against
other untrusted clients that may still have filesystem-wide data-tag or
pool-wide read caps. If such clients exist, use an independently qualified
dedicated backend/filesystem or obtain a separately approved owner migration;
do not change foreign keys as a side effect of this feature. Cluster/service
administrators and the trusted publisher/issuer remain outside consumer isolation.
No current-cloud capability census or dedicated-backend qualification is implied
by the local source tests.

### Operator handoff for the observed backend

Approved read-only observations found Ceph19.2.3/Squid, filesystem `manila`,
data pool `manila_data` and existing worker/share resources still present. The
existing root and original layer use the share's `fsvolumens_…` namespace, not
the new visibility scopes. Its mount does not expose an explicit filesystem
selection; the candidate intentionally refuses to infer the default. The exact
worker key cannot read even its own auth record (exit13). These observations
do not qualify layout-setting or auth-issuer authority.

Before a live test, the operator must provide, without posting key material in
chat or the repository:

1. The approved backend/share identity and a pre-mounted root with an explicit
   kernel-visible filesystem selection, plus a statement/evidence that other
   untrusted clients cannot read its new namespaces with broader pool/tag caps.
2. A publisher identity permitted to set the empty scope-directory layout and
   write the intended pool/namespaces. Do not repurpose the retained worker rule
   or rewrite existing layer layouts as an implicit migration.
3. A dedicated issuer identity with reviewed auth-command authority, and private
   minimal Ceph config/keyring paths owned by the executing API UID. Ordinary
   global `ceph.conf` permissions or renaming an admin key are not qualification.
4. The SQL profile and offline artifact preparation, and separately approved
   source-package, allocation/cleanup expiry and cumulative CPU/resource limits.
   No new GPU allowance is requested by this feature.

A run's key reads its selected **security scope** (personal, project, or public),
not just one image within that scope. Do not treat it as confidentiality between
mutually untrusted workloads sharing that audience. Neither that scope model nor
auth-record deletion provides attestation or immediate eviction of a live client.

The operator selected preparation outside this assistant's current read-only
window. Until it is supplied and the exact deployment/test resources are
approved, keep profiles inactive and report native warm-start acceptance pending.

### Remote image worker capacity

Off by default: `palimpsest_hub_build_capacity_scheduling: false` keeps admission,
stored jobs, claims and the rendered containers as in the previous version, and any
worker may claim any job. Enable it only for a build worker that is not always large.

With it, the Hub API gives each image job a size class. A job is `small` if the
compressed layers of its registry images plus its context stay below
`palimpsest_hub_build_large_threshold_bytes` (1 GiB). Everything the Hub cannot
measure counts as large: recipe builds, a failed lookup (repeated while the job is
queued), registries outside `palimpsest_registry_hosts`, remote `ADD`, and any `RUN`
with network access. A hint can only raise the class: `small` never lowers a measured
or unmeasurable `large`. Compressed size is not a RAM guarantee, and two things are not
bounded at all: what an offline `RUN` generates or unpacks, and `ONBUILD` instructions
inherited from a base image, which the Hub does not see. Submit such builds with
`build_size: large`. A worker that reports the capacity `small` gets only
small jobs, large ones stay queued. A worker that reports nothing gets every job.

#### Database step

The classes are stored in one new table, `palimpsest_hub_image_job_sizes`, without
foreign keys. The step is one run of the **new** API image's `palimpsest-hub-bootstrap`
under the usual rules of this guide (writers drained, paired SQL/CAS backup). On a
schema bootstrapped by the previous version it executes exactly one statement:

```sql
CREATE TABLE palimpsest_hub_image_job_sizes (
  job_id CHAR(36) NOT NULL,
  requested VARCHAR(16) NOT NULL,
  measured VARCHAR(16) NOT NULL,
  size_class VARCHAR(16) NOT NULL,
  checked_at DATETIME(6) NOT NULL,
  PRIMARY KEY (job_id)
);
```

- It is needed **before capacity scheduling is enabled**, not before the new version
  runs: with the default setting the Hub never touches the table. Enabled without the
  table, every image job submission fails and stores nothing.
- `kolla-ansible reconfigure` does not run the bootstrap. `deploy` and `upgrade` run it
  on the first `palimpsest` host without draining anything.
- The previous Hub version keeps working with the table, next to new replicas and after
  a rollback, and its bootstrap leaves the table alone. Jobs it admits have no row and
  count as large until a new replica measures them.
- `palimpsest-hub-migrate-data` needs a destination bootstrapped by this version; the
  source may lack the table.

#### Rollout

Autoscaling, capacity scheduling and managed storage stay off during the rollout, so it
needs no database step.

1. Reconfigure the three API hosts one at a time, each with `--limit HOST` (see the
   [rollout procedure](#current-production-rollout-procedure-and-gates)). Continue only
   when that host's `/v1/ready` answers 200. Old and new replicas share the queue.
2. Then, while no job runs, reconfigure the build worker with
   `palimpsest-build-worker.yml`.

Rolling back any of them at this stage needs only the previous image.

#### Optional deployment-host autoscaler

This is an opt-in controller for one build server, not a general Nova scheduler. The
Kolla role neither installs nor enables it. It resizes the server between a small and
a large flavor:

- Small to large as soon as a large job is queued. Claims stop at once and the running
  job may finish.
- Large to small after 30 minutes without large demand, when nothing runs and **every**
  API replica reports capacity scheduling.

Requirements:

- A dedicated **volume-backed** worker VM whose control directory is on the persistent
  boot volume, not on ephemeral storage, tmpfs or the scratch mount. Disable Docker
  live-restore on it.
- Nova with `AggregateInstanceExtraSpecsFilter`, resize to the same host allowed and
  automatic resize confirmation off (`resize_confirm_window = 0`).
- Two flavors used by nothing else, 8192 and 65536 MiB, both with
  `aggregate_instance_extra_specs:build_worker=dedicated`, without ephemeral or swap
  disk, and with disk values that fit the same boot volume. The large one is private.
- A host aggregate with exactly the property `build_worker=dedicated`, no availability
  zone, and no other use of this key and value.
- An `openstack` command with the Placement plugin that logs through keystoneauth with
  `--debug` (the normal client does). Its account must see the server's host, migrations
  and actions (`server migration list`, `server event list`, microversion 2.59), provider inventories and usages including
  nested providers, change this aggregate, and resize, confirm and revert this server.
  Provide its authentication through the service's `EnvironmentFile`, never in the JSON,
  globals, command arguments or the repository.

The large profile is 64 GiB of RAM (65536 MiB), a 62g container and 53687091200 bytes
(50 GiB) of scratch on a 56 GiB ext4 image in a 57 GiB tmpfs. This is measured: on
2026-12-27 a CUDA PyTorch import failed on a 48 GiB worker (46g container, 40802189312
bytes of scratch) after 496 s with `io_errno` 28 (ENOSPC), and the same image succeeded
with these sizes. The runs qualify the sizes, not a resize by this scaler.

Install `build_autoscale.py`, `build_autoscale_ansible.py` and
`build_autoscale_guest.yml` on the deployment host, and `build_autoscale.py`,
`build_autoscale_guest.py`, `palimpsest-build-ram` and its service (optionally the trim
timer) on the worker VM, at the paths used below. Always install the scripts of one
version on both; the role of this version needs the guest helper of this version. All identifiers are placeholders.

Deployment host `/etc/palimpsest/build-autoscale.json`:

```json
{
  "enabled": false,
  "server_id": "REPLACE_WITH_WORKER_SERVER_UUID",
  "boot_volume_id": "REPLACE_WITH_WORKER_BOOT_VOLUME_UUID",
  "flavors": {
    "small": {
      "id": "REPLACE_WITH_SMALL_FLAVOR_ID", "name": "build-small",
      "ram_mib": 8192, "memory_gib": 6, "scratch_bytes": 4294967296
    },
    "large": {
      "id": "REPLACE_WITH_LARGE_FLAVOR_ID", "name": "build-large",
      "ram_mib": 65536, "memory_gib": 62, "scratch_bytes": 53687091200,
      "tmpfs_gib": 57, "image_gib": 56
    }
  },
  "aggregate_id": "REPLACE_WITH_AGGREGATE_ID",
  "aggregate_key": "build_worker",
  "aggregate_value": "dedicated",
  "providers": {
    "compute-a": "REPLACE_WITH_ROOT_PROVIDER_UUID_A",
    "compute-b": "REPLACE_WITH_ROOT_PROVIDER_UUID_B"
  },
  "gpu_resource_classes": ["VGPU", "CUSTOM_GPU_*", "CUSTOM_PCI_GPU_*"],
  "allow_free_gpu_hosts": false,
  "hub_origin": "https://hub.example.test",
  "hub_replicas": ["http://api-a.example.test:8020", "http://api-b.example.test:8020", "http://api-c.example.test:8020"],
  "worker_key_file": "/etc/palimpsest/build-worker.key",
  "hub_ca_file": null,
  "openstack": ["/usr/bin/openstack"],
  "guest_command": ["/usr/bin/python3", "/usr/local/sbin/build_autoscale_ansible.py", "/usr/bin/ansible-playbook", "/etc/kolla/inventory", "build-worker", "/usr/local/share/palimpsest/build_autoscale_guest.yml", "/usr/local/sbin/build_autoscale_guest.py", "/etc/palimpsest/build-autoscale-guest.json"],
  "reconfigure_command": ["/usr/bin/kolla-ansible", "reconfigure", "-i", "/etc/kolla/inventory", "--limit", "build-worker", "--playbook", "/opt/kolla/share/kolla-ansible/ansible/palimpsest-build-worker.yml"],
  "globals_file": "/etc/kolla/globals.d/90-palimpsest-build-autoscale.yml",
  "state_file": "/var/lib/palimpsest-build-autoscale/state.json",
  "failure_file": "/var/lib/palimpsest-build-autoscale/failure.json",
  "lock_file": "/var/lib/palimpsest-build-autoscale/scaler.lock",
  "shrink_after_seconds": 1800,
  "drain_timeout": 5400,
  "retry_seconds": 120,
  "transition_timeout": 600,
  "guest_timeout": 240,
  "reconfigure_timeout": 900,
  "role_lock_alert_seconds": 1800,
  "resolve_min_seconds": 300,
  "max_failures": 3
}
```

- `flavors` is the only place to set sizes; omitted ones take the values shown. The
  scaler passes them to the worker and generates the Kolla globals from them. It exits
  without contacting anything unless `ram_mib` > `memory_gib` (at most 99) >
  `scratch_bytes`, `image_gib` < `tmpfs_gib`, scratch is within 15/16 of the RAM image
  and tmpfs within 15/16 of the guest RAM. The role repeats these checks. Test an edit
  with `build_autoscale.py CONFIG --print-globals large`. Change sizes only while the
  worker is small and no transition is pending.
- `providers` maps exact Nova host names to Placement root provider UUIDs. List every
  host the worker may use, and in `gpu_resource_classes` every GPU class your inventory
  reports, also on child providers; a missing class makes its GPUs invisible here.
- `hub_replicas` lists the direct origin of **every** API replica, not the load balancer.
  Without it, or if one does not report `"build_capacity_scheduling": true` at
  `/v1/ready`, the worker stays large.
- `openstack` must run the direct OpenStack client on the scaler host. Do not use a
  `docker exec`, `ssh`, shell or other wrapper: the scaler relies on the client's own
  debug log and process lifetime. Obvious wrappers are rejected at config check; a
  custom script may not be detectable. A timeout with no resize POST in the log is
  inconclusive, not proof that Nova never received the request.
- `drain_timeout` must exceed the build timeout. A role lock blocking the worker for
  `role_lock_alert_seconds` (default 1800) is an alert. `resolve_min_seconds` (default
  300) is the minimum wait before a disposition, not proof that a request expired.
- `reconfigure_command` must reach only the worker, read `globals_file` and pass the
  environment variable `PALIMPSEST_BUILD_AUTOSCALE_TRANSITION` on to Ansible. A wrapper
  that drops it is refused by the role.
- Another guest transport may be used if it accepts
  `ACTION MODE SCRATCH_BYTES TMPFS_GIB IMAGE_GIB TRANSITION`, runs on exactly that VM and
  prints the helper's JSON answer.
- `hub_ca_file: null` uses the system trust store. Create the state and globals
  directories first and keep all these files operator-only.

**Free memory.** Nova keeps the old allocation until the resize is confirmed, so growing
on the same host needs room for both: 8 + 64 GiB. The scaler therefore requires, on
every host including the current one, room for the whole target flavor beside everything
allocated there. Expect the worker to move on most resizes; hosts without a free GPU
come first, then the current host. If none fits, nothing is stopped, large jobs stay
queued and the service log names each shortfall (`deferred: no host fits the large
flavor (compute-a: MEMORY_MB free 49152 < 65536; ...)`). This is a forecast; Nova
decides.

Worker `/etc/palimpsest/build-autoscale-guest.json`:

```json
{
  "container": "palimpsest_hub_build_worker",
  "docker": ["/usr/bin/docker"],
  "docker_service": "docker.service",
  "storage_service": "palimpsest-build-ram.service",
  "work_path": "/mnt/palimpsest-work",
  "ram_path": "/mnt/palimpsest-ram",
  "control_path": "/var/lib/palimpsest-build-control"
}
```

Worker `/etc/default/palimpsest-build-ram`, without tmpfs or image sizes, which come from
the mode file:

```sh
PALIMPSEST_BUILD_WORK=/mnt/palimpsest-work
PALIMPSEST_BUILD_RAM=/mnt/palimpsest-ram
PALIMPSEST_BUILD_MODE_FILE=/var/lib/palimpsest-build-control/mode
```

If you change these paths, change `palimpsest_build_worker_managed_host_path`,
`_control_host_path`, `_guest_helper` and `_guest_config` to match.

#### Enabling

All APIs and the worker must run this version, and all APIs must honour capacity before
a worker reports one. Keep this order:

1. Run the [database step](#database-step).
2. Set `palimpsest_hub_build_capacity_scheduling: true` and reconfigure the API hosts one
   at a time. Every replica's own `/v1/ready` must then contain
   `"build_capacity_scheduling": true`.
3. Hand the worker's claim journal over, below. The VM must already have the flavor of
   the profile chosen there.
4. Install `palimpsest-build-autoscale.service` and `.timer`. Run the service with
   `"enabled": false`; it only logs what it would do. Then set `true` and start the timer.

**Initial journal hand-over**, on the worker VM as root. The journal holds the worker's
claim identity; never create, copy or reset it by hand.

1. Stop the worker container. Its `worker.json` must say `"phase": "idle"`; otherwise
   start the worker again, let it settle and repeat.
2. Move the journal. `DIRECTORY` is the one that holds `worker.json` now: the scratch
   volume's mountpoint (`docker volume inspect`) plus any subdirectory selected with
   `palimpsest_build_worker_work_path`, or `/mnt/palimpsest-work/worker` for the RAM
   layout of `palimpsest-build-ram`. Do it before unmounting that.

   ```sh
   install -d -m 0700 /var/lib/palimpsest-build-control
   python3 /usr/local/sbin/build_autoscale_guest.py \
     /etc/palimpsest/build-autoscale-guest.json import-journal DIRECTORY
   ```

   It must print the phase `idle`, the channel and the sequence. After `refused` or
   `busy` do not continue; repeating the command is safe. The old file is renamed to
   `worker.json.moved`, on which an unmanaged worker halts instead of claiming.
3. Stop the storage service, install the file `/etc/default/palimpsest-build-ram` above,
   and write `disk` (small, with at least 4 GiB free) or `ram 57 56` (large) plus a
   newline to `/var/lib/palimpsest-build-control/mode`. The first line of
   `--print-globals` shows the content. Start the storage service, then Docker.
4. On the deployment host write the output of `build_autoscale.py CONFIG --print-globals
   small` (or `large`) unchanged to `globals_file`. Remove its variables everywhere else;
   a later file such as `99-palimpsest.yml` would override them.
5. Reconfigure the worker. The role first verifies the mount, the free space and the
   journal. Then check that the sequence in `journal/worker.json` grows on the same
   channel.

A managed worker halts if its journal is missing, is not the one handed over, or is not
on persistent storage.

#### Pausing, latching and maintenance

- **Disable:** set `"enabled": false` and leave the timer running until `state.json` has
  no `phase`. No new resize starts; a pending one is cancelled before its submission to
  Nova and finished or reverted after it, because the worker claims nothing until then.
  Then stop the timer. The worker keeps its size: if that is small, large jobs wait.
- **Latch:** every scaler run exits 1 while `failure.json` exists, even if a pending
  recovery makes progress. No new resize starts. Alerting does not remove a hold or
  issue a resize, confirm or revert. A latched drain stays fenced unless an independent
  cancellation condition is met; disable scaling to cancel it deliberately. Read the first
  recorded `reason` in `failure.json`, the latest unit log, and `state.json`. Correct the
  cause and verify the worker and Nova state before deleting `failure.json`. Do not edit
  `state.json` or repeat a resize by hand.
- **Repeated resize failures:** the configured consecutive-failure limit was reached
  (default three). Fix the underlying failure before clearing the latch. Publishing
  this latch resets the streak; deleting the file does not carry the old count forward.
- **Expired phase while Kolla/Ansible is running:** find the hung playbook on the
  deployment host and its remote tasks. Let it finish or stop it and verify that all
  relevant tasks are gone. The scaler leaves the phase and worker as they were while
  the playbook is running. Let recovery finish before clearing the latch.
- **`role.lock` too old, from a different boot, or unreadable as a current-boot record:**
  the role may have stopped partway through a change. Follow the lock cleanup below.
- **Nova `ERROR`, or `VERIFY_RESIZE` without a pending phase:** stop new scaling and
  inspect the server, action list, migration list and task state. With no phase,
  settle or repair Nova and verify that the worker matches the resulting flavor before
  clearing the latch. With a phase, use the isolated recovery procedure below if the
  scaler cannot continue. Never begin another manual resize or migration to fix this.
- **Unexpected hold or container not running:** when no transition is active, the
  scaler checks the worker even with an empty queue. It also checks before reporting
  a cancellation complete. Find the hold's owner and inspect the worker, Docker and
  the managed journal. Only remove a known abandoned or manual hold once its owner
  is quiesced and no transition depends on it. Do not drop a transition hold. Restore
  the same managed profile using the role; do not recreate or copy the claim journal.
  If cancellation is stuck, disable scaling and stop the timer, wait for any active
  scaler run to finish, and prove Nova is `ACTIVE` on the source flavor with no task
  or outstanding move before running the managed role for that profile. Resume the
  disabled timer to complete cancellation and inspect the result before clearing the latch.
- **Unknown/foreign Nova operation, timed-out recovery or configuration mismatch:**
  compare the alert and `state.json` to Nova and the intended configuration. Fix
  configuration mismatches with scaling disabled. For a pending phase that cannot
  proceed, follow [the disposition procedure](#a-transition-that-needs-a-decision).
- **Manual maintenance:** disable as above first, then the role can run at any time. A
  run with the scaler enabled is also safe for the container: while the role stops,
  replaces or removes the container of a *managed* worker it holds `role.lock` in the
  control directory of the worker VM. The lock and the scaler's hold are taken under one
  file lock, so either the drain waits (`a Kolla run is working on the worker container`)
  or the role fails before touching the container. The role also fails if a resize
  finished since it read its variables; repeat it then. What the lock does not cover:
  - An unmanaged worker has no lock, exactly as before; the scaler must be off for it.
  - Only the container step is locked. The role's earlier steps (key file, image pull)
    may run while the VM is drained or resized and then fail; repeat the run afterwards.
  - Anything that is not this role does not take the lock: `docker` by hand, another
    playbook, `docker.service` or the storage service. Disable the scaler first and wait
    until `state.json` has no `phase`.
  - `palimpsest_build_worker_scaler_transition` set by hand overrides the hold, and the
    scaler then treats the lock as its own. Stop the timer before you use it.
  - `role.lock` records its owning run, the guest boot ID and when it was taken. A
    lock left by an interrupted role still blocks work after a reboot; a legacy lock
    without a boot ID is treated the same way. Reboot proves only that the old guest
    process is gone, not that its controller cannot send another task or that the
    container and layout are consistent. To clear it, disable scaling, stop the timer
    and wait for any active scaler run to end. Stop or wait for all relevant playbooks
    on the deployment host and verify that no relevant Ansible tasks remain on the
    worker. Check the lock, hold, container, mount layout and persistent claim journal
    against the pending phase or expected profile. Only after proving the role is
    abandoned and no task can resume, remove
    `/var/lib/palimpsest-build-control/role.lock` without touching the hold or journal.
    Resume the disabled timer to reconcile the phase before allowing new resizes.

  To stop claims intentionally, first disable scaling and wait for the phase to clear,
  then stop the timer. Write non-JSON text to `/var/lib/palimpsest-build-control/hold`
  and wait until the journal is idle. Remove that manual hold when done before
  restarting the timer.

- **Role refusal:** while a resize holds the worker, every role action on it, including
  `stop` and `destroy`, fails with `A resize holds this build worker`; the role checks at
  the start, again directly before it touches the container, and with managed storage once
  more when it takes its lock. Let the timer finish.
  Only if it cannot, override with
  `-e palimpsest_build_worker_scaler_transition=ID`, using the ID from the message.

#### A transition that needs a decision

The scaler submits a resize once and goes on only with proof of the outcome: the answer
to its own request, the request id in Nova's action list, and the one new migration with
the expected type, source, destination and flavors. It stays held, touches nothing and
reports `operator needed` when

- it was interrupted between the submission and saving the answer, or the answer was lost
  without a request id: the request may still take effect at any time;
- Nova shows another resize, migration or evacuation of this server since the submission.

It never confirms or reverts in these cases. Decide by hand:

1. Disable scaling, stop the timer, and wait for the active scaler service and its
   Kolla/Ansible tasks to exit. Keep the hold. On the deployment host, make sure that
   no `openstack ... server resize` for this server is left (`ps -ef | grep resize`).
2. Look at the server, its actions and its migrations:

   ```sh
   openstack server show SERVER -c status -c OS-EXT-STS:task_state -c flavor
   openstack --os-compute-api-version 2.59 server event list --long SERVER
   openstack --os-compute-api-version 2.59 server migration list --server SERVER
   ```

   A request that the client sent but Nova has not recorded can wait in a proxy or an
   overloaded API. If no resize action appears, wait until the API and its proxies have
   dropped every request of that time (their longest timeout, or a restart).
3. Settle Nova yourself: confirm or revert a pending resize, or repair the server, until
   it is `ACTIVE` with one of the two build flavors and without a task.
4. Tell the scaler that nothing of this transition is under way in Nova any more. The ID
   is in the message and in `state.json`:

   ```sh
   python3 /usr/local/sbin/build_autoscale.py /etc/palimpsest/build-autoscale.json --resolve ID
   ```

   It shows the latest Nova action and migration and refuses an empty ID, an unsettled
   server, a resize command still running on this host, or a submission younger than
   `resolve_min_seconds`. The minimum is measured from the recorded submission start
   or, when recorded, the client exit; for older state with no timestamp, the first
   resolve attempt starts the wait. This does not replace waiting out the infrastructure
   timeouts above. A successful recording prints `resolved` even though the process
   exits 1 while the failure file is present.
5. Restart the timer with scaling disabled. Let the scaler set up the worker, verify
   that it has returned to service and `state.json` has no phase, then clear the latch
   and enable scaling when appropriate.

Nova's confirm and revert do not name a migration. The scaler checks the identity
directly before them, but an operation that another administrator starts within that
second is not excluded. Do not take manual Nova action on this server while `state.json`
has a `phase`, except for the isolated repair above with the scaler stopped. Disable
scaling and wait for the phase to clear before any manual Docker or storage work.

#### Going back

In this order:

1. Disable the scaler, preferably while the worker is large.
2. Hold the worker by hand until its journal is idle, stop the container, delete the hold,
   and return the journal with `export-journal DIRECTORY`, the counterpart of
   `import-journal`, to the existing directory it came from. If it reports that the
   journal is not idle, restore the hold, start the container and repeat. For the RAM
   layout first restart the storage service without `PALIMPSEST_BUILD_MODE_FILE`.
3. Delete `globals_file`, set the unmanaged limits for the VM's current size, and
   reconfigure the worker. The role refuses the unmanaged layout until step 2 is done.
4. Set `palimpsest_hub_build_capacity_scheduling: false` and reconfigure the API hosts one
   at a time. Earlier, a small worker would be given large jobs.
5. Only now roll images back. The previous API needs no database step and leaves the
   table; keep it. The previous worker ignores the hold and the managed journal and would
   start a new claim identity, so never run it on the managed layout.

Simulated tests do not qualify this on real Nova, Placement, guest storage or Docker.
