## Context

`spec.md` M5.2 records the December 2 owner decisions. Iteration 22 revisions 2–4
leave selectable volumes in M52-05, not M52-02. M3-09 preserves separate volumes on
instance deletion. Neither an instance upper nor baked workspace counts as M52-05 evidence.
The prerequisite `add-devcontainer-json-support` (PR #140) owns all other config,
publication and access rules. The existing managed lane denies `mounts` even when empty
and denies otherwise-valid launch with `409 devcontainer_runtime_unavailable`.

### Source anchors at `91953c8`

- `docs/devcontainer.md`, `services/devcontainer.py` and `services/devcontainer_binding.py`:
  bounded JSONC, private profile digest, exact creator/job/publication, no worker runtime
  inputs, guest checks and pre-allocation runtime refusal.
- `services/instances.py` uses `conn.block_storage`, exact provider IDs and preparation
  markers to reconcile boot volumes. `get_exact_prepared_volume` distinguishes proven
  404 from an inconclusive read. `inspect_boot_volume` verifies the original root and
  rejects unknown delete-on-termination attachments. These are patterns, not ownership
  evidence or attachment authority for data volumes. Data volumes never use the boot
  mapping's `delete_on_termination=true` or boot-volume cleanup operation.
- `services/migration_payloads.py`, `services/ceph_scoped_store.py` and
  `services/published_images.py` verify existing Manila **publication** bindings.
  Publication shares, directories and credentials are not development storage.
- `services/preflight.py` uses `PreflightNeed` for launch resource checks and
  `shared_files` for the Manila catalog check; quota failures use `preflight_failed`.
  `services/instance_lifecycle.py` uses a Keystone Trust for idle auto-shelve and
  push-only guest reports, which do not give the worker a trusted quiesce channel.
  `services/native_instances.py` uses the `ceph-namespace-v1` issuer as a precedent
  for separating scoped Ceph credentials from tenant Manila access rules.
- `src/palimpsest_local/cli.py`, `runtime_types.py` (`RunVolumeIntent` and
  `_valid_mount_path`), and `project_volumes.py` define the native named-volume
  grammar, lexical validation, local custody and sizing. Reuse the pure name,
  path and `:ro` rules, not local disk discovery, the ext4-only intent type,
  or local backend and cleanup behavior.

## Decisions and scope

### Owner-fixed decisions

| Owner-fixed | Contract |
| --- | --- |
| Backends and selection | Cinder and Manila CephFS; existing volume by ID or Hub-created in launch from name and size. Record Hub-created ownership. |
| Quotas | OpenStack project count and total govern Hub creates; Hub per-volume maximum is 100 GiB. |
| Manila layout | One share per project; one subdirectory per volume; path-scoped CephX keys per volume. |
| Attachment | Cinder at most one VM; Manila at most one RW VM plus multiple RO VMs concurrently. RO is enforced at attachment, not merely in UI or mount flags. |
| Mount policy | `type=volume` only; at most eight per VM; targets under `/workspaces`, `/mnt`, `/data`, the working user's home, `/opt` or `/srv`. No arbitrary host bind, sockets, tmpfs or automatic attachment. |
| Lifecycle and disclosure | Reattach on resume; instance deletion detaches and preserves; explicit separate volume deletion; no Hub backup; UI and CLI disclose it. |
| Managed launch | Owner broker undecided. No workaround or live managed attachment proof before qualification and scoped approvals. |

### Design choices

- Closed config object/string forms and familiar CLI `NAME:/guest/path[:ro]` syntax
  for assertions only. Use exact local logical-name grammar, one-to-one selector
  binding, no name lookup, no anonymous sources, no hotplug, no project auto-adoption
  and no public ownership transfer. Hub delete has no local-style cascade flag.
- Verify ownership directly on first selection and record exact provider provenance.
  Seal mode in one reservation per volume/instance, held even while stopped.
- Strict descendant targets, no symlinks or overlap, pre-existing empty mountpoints,
  and no covering cwd or system/runtime roots. Pending owner clarification, only
  the verified workload account's home can extend the fixed allowlist.
- Use qualified ext4 for Cinder. Mount `nodev,nosuid,noexec` as a conservative
  default; this excludes direct execution from data volumes. Per-attachment
  CephX keys refine the per-volume rule: each key remains path-scoped to one volume.
- Initialize only a new, empty volume root at first RW attach. Do not change
  an existing volume's ownership or mode, or initialize on an RO attach.
- Pending owner approval of the M4-10 exception, disable idle auto-shelve for
  volume-bound instances. Use provider-only proof for instance delete.
- Create through launch only. Use durable intents and additive exact-identity
  records; retain read/reconcile tooling on rollback. No destructive garbage collection.

## Config, selection and user surfaces

This replaces only the combined `workspaceMount`/`mounts` row in PR #140's field table:

| Property | Upstream meaning | Managed CPU dev policy |
| --- | --- | --- |
| `workspaceMount` | Override the automatic workspace mount | Denied on presence, even empty. The baked workspace is unchanged. |
| `mounts` | Docker-style additional mount descriptions | Optional array of named `type=volume` intents only. `[]` is explicit no mounts. No source resolution or allocation during import. Each intent requires a caller-supplied launch selection. |

Accepted element forms are `{"type":"volume","source":"cache","target":"/workspaces/cache","readonly":true}`
and `type=volume,source=cache,target=/workspaces/cache,readonly`. Object `readonly`
is a Palimpsest extension, not a field in the upstream Mount object schema. Its value
is a JSON boolean; the only string marker is bare `readonly`; absence means RW.
String grammar accepts the three `key=value` tokens in any order and optional bare
`readonly`, with no token trimming, quoting, escaping, empty tokens or extra `=`.
Reject ambiguous/repeated keys and JSON members. No Docker `src`, `dst`, `ro`,
`volume-*`, `consistency`, propagation, driver, URI or option pass-through.
Any explicit non-volume type is policy denial after basic shape validation; never
interpret a denied source as a path. Missing `source` in a volume intent is invalid,
not an anonymous volume request. Repeated source aliases are invalid; equal or nested
targets are policy-denied. Reuse the local duplicate-name and duplicate-target reasons.

`source` uses the named-volume logical-name grammar `^[a-z0-9][a-z0-9_.-]{0,62}$`,
shared by `RunVolumeIntent` and the local store. It is the same logical name as
`NAME` on the CLI and the exact key in the Hub selector map, not a lookup by label,
provider name, UUID, vendor handle or filesystem path. Local KVM/Lima volumes and
Hub volumes have disjoint identity/custody namespaces. Freeze normalized
`{source,target,readonly}` entries in the private, versioned profile digest, never
in OCI metadata, worker claims, an archive, or public image metadata.
Do not resolve `${...}`, `~`, shell syntax or environment variables. A target outside
the fixed roots is only a potential home descendant if it is below `/home`; the guest
must prove the actual home condition. Hard-denied paths cannot qualify as home.

`POST /v1/instances` extends the exact managed job launch with an optional `volumes`
object, for example:

```json
{
  "cache": {"volume_id": "4e359e82-6be6-47c0-ada1-8c26a3bb422b"},
  "scratch": {"create": {"backend": "manila", "name": "project-cache", "size_gib": 20}}
}
```

Each alias must match exactly one sealed config source; launch provides neither target
nor mode. Reject missing/extra aliases, mixed selector arms and duplicate resolved
volumes. A Cinder UUID can identify the caller's existing provider volume directly;
no separate registration applies. Manila uses an opaque ID from an existing owned
subdirectory record in the configured project share; the share ID is not a volume ID.
For a previously unseen ID, record the verified binding as `origin: existing` under
the selection fence and expose it in owner inventory. Preserve the origin of volumes
already recorded as Hub-created. Names are never a lookup or a substitute for proof.

Create `name` follows the same logical-name grammar but labels the volume independently
of its alias; it is not a path or a unique key. Use integer `size_gib`, not bool or string.
Bind caller, scope, request UUID, canonical selector map and ordered sealed mount plan
into the instance request digest. Preassign new volume IDs durably by request and alias.
An exact, still-authorized replay returns its existing receipt without consuming quota
or repeating effects; a changed descriptor conflicts. Never bind a new ID at resume.

| Hub API | Proposed CLI | Outcome |
| --- | --- | --- |
| `GET /v1/volumes` | `palimpsest instance volume ls` | 200, bounded owner-scoped cursor page. |
| `GET /v1/volumes/{id}` | `palimpsest instance volume inspect ID` | 200, owner-visible status, safe failure code and attachment summary. |
| `DELETE /v1/volumes/{id}` | `palimpsest instance volume rm ID` | 202 on delete admission or pending replay; 204 for a proven deleted owner tombstone. |
| `POST /v1/instances` with `volumes` | `palimpsest instance create --volumes-json JSON` | 202 on qualified launch admission; CLI uses the same JSON selectors. |

Creation is part of `POST /v1/instances`, not standalone `POST /v1/volumes`.
Keep local `palimpsest volume create|inspect|rm` and local `--size` MiB/GiB parsing
unchanged. Hub launch selectors specify integer `size_gib`; do not round local sizes.
On `instance create`, optional repeatable `--volume NAME:/guest/path[:ro]` reuses the
local parser's token grammar, exact duplicate-name and duplicate-target checks, and
messages. When present it asserts the exact tuple set against the immutable mount
summary in the creator-scoped job detail; mismatch fails before submitting launch.
Expose only the normalized mount name, target and mode in that owner view, not other
private profile fields. Assertions cannot replace `--volumes-json`, add storage or set
target/mode. API still verifies the exact sealed job and ignores no conflicting data.

Backend enum is `cinder|manila`. SDK and dashboard use the same schema; clients do not
retry mutations automatically. Show IDs, name, backend, size, state, origins and safe
per-instance mode/status to the authorized owner; never show export paths or CephX
identities. Show `backup: "none"` in JSON. Show **No backup** on CLI and dashboard
create, selection, inventory and detail; explicitly explain user responsibility for data
copies outside this service. `instance volume rm` is an explicit destructive operation;
the dashboard requests confirmation of the exact ID separately from instance delete.
Hub `instance rm` has no `--volumes`. Hub instance DELETE takes no query parameters
or body in any lane; reject any such input with 422 `volume_invalid` before an effect.
This only tightens validation for ordinary instances. Local `palimpsest rm --volumes`
and `palimpsest compose down --volumes` cannot affect Hub resources.

## Authority, validation and errors

Use existing `_legacy_writer` / `fresh_writer` on launch; their project-write 403
is unchanged and precedes lookup. Require exact original human user/project authority
for effects and owner-scoped read permission for inventory/detail. For volume routes
use `volume_forbidden` when that action is missing. Refresh authority at each provider
mutation and resume; no API key or blanket project-admin override. If authority is lost,
withhold readiness and use only separately scoped cleanup authority for recorded effects.

On Cinder selection, do an exact ID lookup under the requested project and require
provider project and `user_id` to match the caller. Missing, foreign or mismatched
ownership is not found; missing required provider fields fail closed. Require
`available`, non-bootable, not multiattach, no attachments and a supported filesystem.
Verify filesystem before guest use through the qualified storage path, not editable
metadata; repeat custody/attach checks under the provider fence. Record provider
ID, user/project, observed state, size and trusted provenance on first use; a stored
receipt alone never replaces fresh proof. A volume held by any other VM conflicts.

On first use, prove authoritative Cinder lineage: a `source_volid`, snapshot or
backup and its source chain must have verifiable caller/project ownership. Refuse a
foreign source as `volume_not_found`; unavailable, incomplete or ambiguous lineage
proof makes the backend unavailable for that selection. Do not trust caller metadata
or infer an original blank volume from a missing lineage field.

On Manila selection, resolve the ID from the trusted storage adapter's subdirectory
registry. Require exact owner user/project, configured share ID, subdirectory identity
and size. Prove that directory and its isolation; no caller-supplied path, share, owner
metadata or key substitutes for proof. Record observed provider provenance on first use
and check per-mode reservations under the fence.

Require service/operator share custody and a dedicated Ceph issuer, following
`ceph-namespace-v1` and `_namespace_manager`'s operator keyring and exact binding
pattern. Request workers cannot read the keyring. Limit MON auth command caps to the
managed entity prefix and enforce that issued caps are confined to the configured
volumes root and each volume's OSD namespace. Qualify those effective constraints;
never supply a cluster-wide issuer key. Ordinary project members cannot create/read
Manila access rules or keys, use a parent grant, or bypass subdirectory custody.

Throughout custody, fence direct Cinder/Nova attach/detach, transfer, delete,
snapshot, clone (`source_volid` or derived snapshot/backup), backup creation,
upload-to-image, retype/migrate and extend. This can block the owner's own direct
API delete; the explicit Hub volume delete remains the supported product path.
Keep exact customer project identity and quota. Refuse the backend if the
deployment cannot fence these effects or prove ownership/lineage at first use.

Validation order:

1. Authenticate and enforce actor/project action. Decode bounded requests with closed
   shapes and no mutation. Import validates JSONC limits, mount shapes and token grammar
   before policy; apply existing `${` diagnostics and deterministic bounded pointers.
2. Launch verifies the exact private managed job/publication/profile, CPU dev, restart
   and immutable replay binding. Accept the retained original policy for profiles
   without mounts and the new version only when enabled. No policy reinterpretation.
3. Before any resource lookup, enforce at most eight entries (policy denied), then
   exact alias completeness and duplicate explicit IDs (invalid). Nine entries against
   eight sealed aliases is a limit refusal. Structural errors from step 1 still win.
4. For a well-formed new launch, require the qualified broker before resource lookup,
   quota or any effect. No broker means the existing 409 for otherwise-valid input.
   Gate managed resume too; carrier chroot, logs and addresses are not qualification.
   Then verify ownership and backend; recheck conflicts, quota and mutation authority
   under durable fences. Resolve exact replay before new quota use.
5. In a qualified private guest before sessions/readiness or data grants/attach, verify
   workload/session identities, cwd and all target paths. Guest-dependent failure is a
   terminal instance receipt, not a late HTTP error on the admitted request.

| Status | Stable code | Meaning |
| --- | --- | --- |
| 401 | Existing auth failure | Missing/invalid token. |
| 403 | Existing writer 403 / `volume_forbidden` | Existing writer denial for launch; `volume_forbidden` for a volume-route action denial. |
| 404 | `volume_not_found` | Absent or not owned/visible, including cross-project and other-user IDs; not an ownership oracle. |
| 422 | `devcontainer_invalid` | Malformed mount shape, lexical target syntax, or missing required field. |
| 422 | `devcontainer_unsupported` | Substitution or unsupported option/field; existing pointers and redaction. |
| 422 | `devcontainer_policy_denied` | Forbidden mount type, prohibited target/overlap, more than eight or disallowed lane. |
| 422 | `volume_invalid` | Malformed volume request, missing/extra selector alias, duplicate volume, bad size shape or parameters/body on instance DELETE. |
| 409 | `devcontainer_runtime_unavailable` | Exact otherwise-valid managed request without qualified runtime. |
| 409 | `devcontainer_binding_invalid` / `devcontainer_conflict` | Bad managed binding / conflicting instance replay. |
| 409 | `volume_conflict` / `volume_attached` | Conflicting volume replay or verified incompatible custody / attachment or retained reservation conflicts. |
| 413 | `volume_size_limit` | A new volume exceeds 100 GiB. Does not resize or disqualify an existing volume of greater size. |
| 409 | `preflight_failed` | Existing preflight failure envelope; `failures[].check="quota"` for project count/space denial or quota usage unreadable at preflight. |
| 503 | `volume_backend_unavailable` | Backend unqualified; required provider identity, capability, Manila quota policy or fencing cannot be proved. |

Keep the existing devcontainer diagnostic envelope for converter and binding errors;
use structured `detail.code` for volume API errors. Preserve the existing
`preflight_failed` envelope and overall status rules for combined checks. A definite
provider quota rejection before admission maps to the quota result; after HTTP 202,
use `error_code: "preflight_failed"` with the safe quota check on the operation
receipt. Use `devcontainer_policy_denied` for guest target refusal and
`volume_attach_failed` for a proved mount/attachment failure.
An indeterminate effect is `volume_reconcile_required`,
not safe to replay. Do not echo provider exceptions, paths supplied by another user,
unknown field names or keys; use known field pointers and positions when available.

## Record, quota and provider binding

- Volume: Hub UUID, backend, exact original `owner_user_id`/`project_id`, name, origin
  `existing|hub-created`, size in GiB, original request/digest when Hub-created, state
  `provisioning|available|deleting|deleted|missing|error|reconcile_required`, backend
  identity, operation generation, timestamps and one-time root initialization receipt.
  Cinder binds exact provider volume ID and custody proof; Manila binds project share
  ID, subdirectory identity/path, quota reservation and CephX identity family, never a key.
- Attachment: volume/instance UUID, sealed alias, target, `ro|rw`, desired and observed
  state, provider attachment/device identity or scoped CephX grant ID and generation,
  operation ID, lease/fence epoch, timestamps and last safe code. Keep one current
  selection row per instance/volume; preserve previous operation outcomes for recovery.
- Store durable effect intents before issuing provider operations. Enforce unique
  provider object identity across Hub records, exact owner filters, and immutable owner,
  provider binding and scope. No volume is an instance-owned child with cascade delete.

Build one launch preflight with `PreflightNeed.volumes = 1 + new_cinder_count` and
`volume_gib = boot_gib + sum(new_cinder_gib)`. Set `shared_files=true` when any
selector uses Manila; this verifies catalog access, not quota. Extend preflight
quota checks to include the approved Manila policy and applicable Cinder type limits.
Check the full boot/data plan and reserve all new volumes in one project transaction
before allocation. Include in-flight reservations; count anything the provider
already charged once. Later provider phases recheck outstanding unspent demand under
the same reservation, not the original total a second time. No automatic retry or
smaller allocation on a racing provider denial. Do not charge existing volume selection again.

Owner decisions (2) and (3) leave a Manila accounting conflict: OpenStack quota
counts shares and share GiB, not subdirectories. Candidate: charge the project for its
one share, bound aggregate directory reservations by that share size and project quota,
and obtain an owner-approved logical volume count rule. The operator must account for the
exact customer project even if the share is service-owned, atomically reserve count/GiB,
and verify hard CephFS directory quotas. All writers participate or are fenced out.
Until the owner resolves the count rule and the operator qualifies it, Manila Hub-create
stays unavailable. No default derived from share count, second share or fallback.
Keep confirmed allocations charged through provider-confirmed deletion/absence.

## Attachment and lifecycle

Use a database-backed project quota fence and exact volume reservations, shared across
Hub replicas. Serialize lifecycle by instance and volume IDs in stable order (instance,
then project quota if needed, then sorted volume IDs); never hold a SQL transaction open
for provider I/O. Commit durable intent and reservations first, then drive bounded effects
under fenced leases. On expired worker ownership reconcile provider observation before
another worker acts; a stale epoch cannot publish readiness or release reservations.

| Event | Desired/observed progression |
| --- | --- |
| Admit | Reserve every selected slot as one transaction, including new volume records and quota. Cinder admits one reservation regardless of mode; Manila admits one RW plus RO reservations subject to each VM's slot cap. |
| Attach | `reserved → attaching → attached` only after exact provider mode/identity and guest target proofs. Publish readiness only when every required volume is mounted with its sealed mode. |
| Stop/shelve | Manual only. Quiesce workload/sessions and flush/unmount before detaching or revoking. Prove absence before `suspended`. Hold the sealed plan and all reservations. |
| Resume | Rerun authority, guest target and provider checks; reacquire physical attachment/grants for the same IDs and modes. No new config read, substitution, fallback volume, format or quota re-charge. |
| Instance delete | Use provider cleanup proof below, not a guest acknowledgement. Release reservations only after exact detach/fencing; preserve both data-volume origins. |
| Failure | Roll back exact acquired attachments in reverse order. Definite clean rollback may release slots for failed initial launch; failed resume retains its suspended plan. Unknown evidence holds affected slots, blocks conflicting operations and records reconciliation. |
| Volume delete | Separately authorized explicit request only; reject any active, pending, suspended or uncertain attachment with 409 `volume_attached`. Fence concurrent selection, verify provider absence of attachments and grants, delete only the exact volume/subdirectory, and confirm absence before tombstone/quota release. |

Default pending the M4-10 owner decision: skip idle-auto-shelve Trust
creation/renewal and make the worker skip volume-bound instances even if a stale
Trust exists. Expose automatic shelving as disabled; compute quota remains in use
until an explicit lifecycle action. Non-volume instances keep existing behavior.
Manual stop/shelve needs trusted flush/unmount proof, not push-only reports. Failure
keeps sessions/readiness fenced and does not settle as `suspended`.

Instance delete works even for an unreachable guest. Under the lifecycle fence, prove
exact server/boot ownership, enumerate all data attachments and verify
`delete_on_termination=false` on each. Unknown or auto-delete data bindings block the
operation; never detach foreign resources. Revoke each exact Manila grant, evict its
MDS sessions and blocklist its corresponding OSD client without affecting other
attachments. Destroy the exact Nova server; verify server absence and no remaining
Nova/Cinder attachment to it. Verify Manila revocation/eviction/blocklist settlement.
Only then release reservations and settle normal boot/upper cleanup; never delete
data volumes. A graceful guest unmount may help but is not required for delete.
Reconcile unknown outcomes against exact provider observations, never blindly replay
a mutating call. A failed proof holds the affected reservations.

If Cinder still shows a stale attachment after exact Nova server absence, hold the
reservation. With separate operator approval bound to the exact server/volume/
attachment IDs, recheck all three, prove the datapath is fenced, and reconcile only
that attachment under the same lifecycle fence. Verify absence before release.
No volume delete, status reset or force-detach of an unproved live attachment.

A Hub-created volume that materialized before launch failed is still an owned volume:
show its ID and status in inventory and the terminal safe receipt. Do not delete it on
rollback, instance delete, timeout or TTL. Proved pre-create absence can release a
reservation; uncertain allocation retains intent until reconciled. A reconciler may
finish a confirmed explicit delete, never invent one. Manila delete touches only the
verified subdirectory and its grants, not the project share. Cinder data disks never
inherit boot-volume deletion. Resume and reconciler never attach an unselected resource.

### Departed-owner cleanup and provider absence

By default no operator destruction route is offered. If the product owner approves
this policy in task 1.4, add `POST /v1/admin/volumes/{id}/cleanup` behind `require_admin`
(human `system:manage`; target project must equal the recorded and approved project).
Require explicit destructive approval bound to that volume and project, and audit
operator, reason and approval reference. At admission and again under the delete
fence, revalidate the operator and use authoritative Keystone checks to prove the
owner has no effective project role (including inherited/group roles), is disabled,
or is deleted. An active owner with a current role blocks deletion; an inconclusive
lookup fails closed. No owner impersonation or automatic deletion on departure.
Apply normal attachment/identity checks and settle any residual attachment separately.

Observation alone may record `missing`. Require an authoritative exact-ID Cinder
404 from an operator read across all projects, or proven subdirectory absence under
the exact verified Manila share/root. A tenant 404 or a transfer is not absence.
Resolve pending intents and prove attachment/grant absence and client fencing before
releasing the debit once (`deleted` only when settling explicit deletion). Missing
IDs block resume. An ambiguous read or unresolved transfer/grant retains quota and
holds reconciliation. Never use observation as authority for a delete.

## Guest mount boundary and secrets

Mount into the verified workload overlay **inside the guest**, not the carrier, host,
builder or base layer. Run a trusted bootstrap mount helper with no untrusted shell
interpolation. Resolve the non-root workload and session accounts as in M52-01/02;
use only the verified workload account's canonical home, not `$HOME`, `remoteUser`
or config metadata. A home can expand the allowlist only if it resolves without
links to a strict descendant of `/home` or of a fixed root and is outside protected
paths. A missing, ambiguous or ineligible home confers no extra targets.

Reuse the native `_valid_mount_path` lexical baseline: canonical absolute POSIX,
no `.`, `..`, repeated/empty separators, trailing slash, `/` or targets in `/dev`,
`/proc` or `/sys`. Also reject NUL/control, backslash, `:` or over 1,024 UTF-8 bytes.
All lexical errors use 422 `devcontainer_invalid` with the safe local reason.
After lexical checks, deny the fixed roots themselves and `/home` itself, and
any target intersecting `/run`, `/etc`, `/root`, `/tmp`,
`/usr`, `/bin`, `/sbin`, `/boot`, `/var`, top-level `/lib*` trees, or trusted identity,
bootstrap/agent/control trees. `/home` is not a blanket allowlist; only the eligible
home subtree qualifies. Compare path components, not string prefixes (except the
top-level `lib*` component). Reject targets equal to/above the verified workspace cwd
or equal/nested mount targets. These policy violations and symlink escapes use
`devcontainer_policy_denied`, as 422 on import or the terminal code in the guest.

Before exposing a workload, pin the overlay root and traverse descriptor-relative
with kernel-enforced no-follow/no-escape (including magic links). Require an existing
empty real directory, with no unexpected mount or substitutions in the path. Do not
create/chown it or traverse storage mounted by another intent. Check real components
and mount identities again before publication; bind by verified target handle in a
private, non-propagating mount namespace while workload/sessions are quiescent. Protect
mountpoint ancestry against rename/replacement by untrusted processes while in use;
refuse targets where the runner cannot enforce this. Persist the target intent, not a
host path or transient FD; verify afresh on resume. Check searchable target ancestry
for the intended identities before mounting. Mount with `nodev,nosuid,noexec`; expose no raw
device or privileged mount/remount interfaces. Exclude these mounts from capture and
any commit or image output, including during stop; writable upper remains independent.

At first RW attach of a Hub-created volume, verify the exact backing root. Manila
must have no entries; ext4 may contain only its provisioning-created, verified
empty `lost+found` directory, not a symlink or mount. Set the backing root to the
verified workload UID/GID and `0700`. Persist completion before workload exposure;
reconcile interrupted initialization under the fence without blindly repeating it.
Never initialize RO, existing, previously initialized or nonempty roots. Do not
change the mountpoint. A different `remoteUser` cannot traverse the initialized
root while it is `0700`; disclose this in the owner view without widening permissions.
RO before the first RW attach also does not bypass filesystem permissions.

Cinder requires a separately qualified Nova/Cinder adapter that proves exclusive
attach and actual hypervisor/device RO for `readonly`, not merely a guest `ro` mount
or optimistically set Cinder metadata. Resolve the exact nonboot disk by attested
provider device identity, never `/dev/vdX` ordering. Use supported ext4; refuse foreign
or unknown filesystems and a dirty RO volume that cannot mount without journal writes
(`ro,noload` only when safe). Never format an existing volume. If supported by the
qualified backend, a separate trusted provisioning path may initialize a provably new,
blank Hub-created disk before offering it, without granting a dev VM RW for an RO
intent. Refuse an unavailable provisioning path instead of formatting on resume.

Manila uses a dedicated project share, immutable subdirectory identity, and scoped
CephX grants tied to that volume path and to each VM's attachment generation. An RO
attachment gets server-enforced read caps and never receives an RW key. MDS path caps
alone are not proof of isolation: qualify MON/filesystem restrictions plus compatible
OSD namespace/layout restrictions preventing direct access to other volumes, and
verify equivalent isolation for existing directories. No shared writable key,
publication credential, parent grant or full-share fallback is delivered to a guest.

Deliver key material only over the qualified private guest channel, bound to verified
instance identity, intended grant/mode and generation, outside the workload. No key in
user-data, environment, request/receipt, logs, CLI, dashboard, image or workspace.
Retain identifiers only in Hub records; confine grant material to the provider and
trusted guest helper's ephemeral memory and prevent guest user access to credentials.
On detach/abort revoke the exact grant and fence its established sessions; confirm
both, leave other readers/writer untouched, and clear material. Rotate by issuing a
fresh grant on resume (no reuse); delete revokes and verifies absence of remaining
volume grants. If reliable per-grant revocation/client fencing cannot be qualified, do
not enable Manila managed attachment.

## Observability, migration and release

Emit bounded stage outcomes and counts for quota, conflicts, attach/detach time,
reconciliation age and unresolved grants; expose safe per-resource state to the owner.
Audit principal/project, exact internal volume/instance IDs, operation, mode, state,
safe code and UTC time. Use low-cardinality metrics; no credentials, raw config, exports,
provider response bodies or guest content. Ambiguous state pages operators for exact
reconciliation rather than reporting cleanup or quota release.

Roll out additive SQL tables through reviewed offline bootstrap/migration with all
writers drained and paired operational backups of Hub state. That infrastructure backup
is not customer volume backup. Backfill no inferred custody from boot disks, image
publications or historic `mounts` refusals. Keep old profiles readable under their own
policy, including no volumes; a new version cannot be parsed as the old one. Default
runtime activation off until the exact broker and each enabled backend are qualified.
On downgrade first block affected import/launch/resume and old mutation ingress; drain
and reconcile effects. Retain tables, profiles, quota and data. Maintain an exact-owner
read/reconcile path using compatible tooling. Never let old lifecycle code manage
volume-bound instances as ordinary ones; no destructive down migration, marker stripping,
cascading delete or rollback-based release of a reservation.

## Open owner questions

- Which confined SSH/console broker and trusted guest control/delivery path should
  qualify? Until decided and proved, managed launch and resume stay fail-closed.
- Does “working user's home” mean `containerUser` (default here) or `remoteUser`?
  Should a different session UID gain access to a new `0700` workload-owned root?
  Default: no. Do not admit both homes or grant access by inference.
- Approve the M4-10 exception for idle volume-bound instances, or require idle
  shelve only once a trusted guest channel can attest quiesce under scoped delegation?
  The proposed default is off; it does not meet M4-10 for these instances.
- How should OpenStack project count quota apply to Manila subdirectories when one
  share contains many volumes (decisions 2 and 3)? Approve or amend the candidate
  share/GiB envelope and define the logical count rule. Manila Hub-create stays off.
- Should standalone authenticated create ever be offered? Default is create in launch only.
- Confirm operator-held Manila share/key custody, quota attribution, OSD isolation and
  eviction/fencing; confirm Cinder RO/microversion, provider fencing, filesystem
  verification and blank-disk provisioning. Should an operator ever destroy a
  departed owner's volume? Default: no; approve the policy and exact scope separately.
- Authorize deployed Afterglow integration and scoped live budget: reviewed release,
  project, users, volumes, VMs, retention/deletion actions and cleanup evidence.

## Qualification

Do not start managed live proof without the qualified broker, prerequisite M4/M5.1
clearance and explicit scoped cloud/VM approval. Local contract tests or backend-only
checks cannot establish managed attachment. Prove writes, RO denial, concurrency,
reattach and explicit cleanup through approved deployed product paths with the exact
build/instance/volume identities and observed outcomes. Neither a ready boot, baked
workspace nor upper survival is sufficient; GATE-05 and FINAL-03 still require M52-05.
