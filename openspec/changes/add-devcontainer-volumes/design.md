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
- `services/image_quota.py` gives examples of exact subject scopes and structured quota
  errors. Do not copy image tiers, limits, usage or admin overrides into volume policy.
- `src/palimpsest_local/cli.py`, `runtime_types.py` (`RunVolumeIntent` and
  `_valid_mount_path`), and `project_volumes.py` define the native named-volume
  grammar, lexical validation, local custody and sizing. Reuse the pure name,
  path and `:ro` rules, not local disk discovery, the ext4-only intent type,
  or local backend and cleanup behavior.

## Decisions and scope

| Owner-fixed | Contract |
| --- | --- |
| Backends and selection | Cinder and Manila CephFS; existing volume by ID or Hub-created in launch from name and size. Record Hub-created ownership. |
| Quotas | OpenStack project count and total govern Hub creates; Hub per-volume maximum is 100 GiB. |
| Manila layout | One share per project; one subdirectory per volume; path-scoped CephX keys per volume. |
| Attachment | Cinder at most one VM; Manila at most one RW VM plus multiple RO VMs concurrently. RO is enforced at attachment, not merely in UI or mount flags. |
| Mount policy | `type=volume` only; at most eight per VM; targets under `/workspaces`, `/mnt`, `/data`, the working user's home, `/opt` or `/srv`. No arbitrary host bind, sockets, tmpfs or automatic attachment. |
| Lifecycle and disclosure | Reattach on resume; instance deletion detaches and preserves; explicit separate volume deletion; no Hub backup; UI and CLI disclose it. |
| Managed launch | Owner broker undecided. No workaround or live managed attachment proof before qualification and scoped approvals. |

Design choices, subject to change through review rather than implicit defaults:

- Closed config object/string forms and familiar CLI `NAME:/guest/path[:ro]` syntax
  for assertions only. Use exact local logical-name grammar, one-to-one selector
  binding, no name lookup, no anonymous sources, no hotplug, no project auto-adoption
  and no public ownership transfer. Hub delete has no local-style cascade flag.
- Exact human user and project custody; initial support only for enrolled, verifiable
  provider storage. One lifetime attachment row per volume per instance with a sealed
  mode, and a logical reservation even while stopped.
- Strict descendant targets, no symlinks or overlapping mounts, pre-existing empty
  mountpoints, no covering the cwd or runtime roots; no automatic UID or mode changes.
- Qualified ext4 for Cinder, provider-enforced RO and guest RO defenses, separate CephX
  grants per attachment and generation, and fail-closed capability and quota probes.
- Additive storage tables, indexed exact identity, durable effect intents, and a
  read-only inventory/cleanup route during rollback. No destructive garbage collection.

## Config, selection and user surfaces

This replaces only the combined `workspaceMount`/`mounts` row in PR #140's field table:

| Property | Upstream meaning | Managed CPU dev policy |
| --- | --- | --- |
| `workspaceMount` | Override the automatic workspace mount | Denied on presence, even empty. The baked workspace is unchanged. |
| `mounts` | Docker-style additional mount descriptions | Optional array of named `type=volume` intents only. `[]` is explicit no mounts. No source resolution or allocation during import. Each intent requires a caller-supplied launch selection. |

Accepted element forms are `{"type":"volume","source":"cache","target":"/workspaces/cache","readonly":true}`
and `type=volume,source=cache,target=/workspaces/cache,readonly`. Object `readonly`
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
Do not resolve `${...}`, `~`, shell syntax or environment variables. A non-allowlisted absolute path
may be a literal home descendant; the converter can record that intent but cannot
approve the home condition. Hard-denied paths fail even if the image claims them as home.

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
volumes. UUIDs refer to Hub-owned records or to existing Cinder UUIDs enrolled as
Hub record IDs, not arbitrary provider lookup tokens. Use an opaque Hub UUID for
Manila subdirectories; the project share ID is not a volume ID. Cinder enrollment and
Manila historical enrollment are trusted custody operations, not public adoption or a
new user privilege. Existing resources may be deleted through Hub only after enrollment
has proven exact owner and covered provider deletion authority.

Create `name` follows the same logical-name grammar but labels the volume independently
of its alias; it is not a path or a unique key. Use integer `size_gib`, not bool or string.
Bind caller, scope, request UUID, canonical selector map and ordered sealed mount plan
into the instance request digest. Preassign new volume IDs durably by request and alias.
An exact, still-authorized replay returns its existing receipt without consuming quota
or repeating effects; a changed descriptor conflicts. Never bind a new ID at resume.

| Hub API | Proposed CLI | Outcome |
| --- | --- | --- |
| `POST /v1/volumes` (`request_id`, `backend`, `name`, `size_gib`) | `palimpsest instance volume create NAME --request-id UUID --backend cinder\|manila --size 20GiB` | 202, owned provisioning receipt; poll by ID. |
| `GET /v1/volumes` | `palimpsest instance volume ls` | 200, bounded owner-scoped cursor page. |
| `GET /v1/volumes/{id}` | `palimpsest instance volume inspect ID` | 200, owner-visible status, safe failure code and attachment summary. |
| `DELETE /v1/volumes/{id}` | `palimpsest instance volume rm ID` | 202 on delete admission or pending replay; 204 for a proven deleted owner tombstone. |
| `POST /v1/instances` with `volumes` | `palimpsest instance create --volumes-json JSON` | 202 on qualified launch admission; CLI uses the same JSON selectors. |

Keep existing local `palimpsest volume create|inspect|rm` unchanged. The Hub
`instance volume create` reuses `--size` MiB/GiB parsing but accepts only whole
GiB after conversion, with no rounding and the Hub's 1–100 GiB limits.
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
Hub `instance rm`/DELETE never offers `--volumes`, an equivalent cascade parameter,
or broad delete. Local `palimpsest rm --volumes` and `palimpsest compose down --volumes`
remain local opt-in behavior and do not reach Hub resources.

## Authority, validation and errors

Use the existing original human project token, exact user/project and project write
checks for create, select, attachment effects and delete. Require owner-scoped read
permission for inventory and details. Refresh write/ownership at provider mutation
boundaries under the current scoped connection, including asynchronous work and resume;
no API-key, blanket project-admin or cross-project inference. If original authority is
lost, stop readiness and retain exact reconciliation state; use only separately scoped
cleanup authority to fence/revoke already recorded grants. Do not grant new access.

Verify existing Cinder IDs by exact scoped lookup and trustworthy user provenance
(e.g. verified provider creator plus current custody with transfer history, or a
trusted enrollment with equivalent proof); neither an editable label nor `project_id`
alone proves user ownership. Verify non-bootable, not the instance root, supported
filesystem/custody and provider attachment state. Manila checks exact project share,
managed subdirectory identity, authoritative owner/size record and qualified storage
policy; no raw path, arbitrary existing share, or arbitrary `cephx` principal is selectable.
If another subsystem can attach or change the same object without enforcement, require
provider fencing and exact rechecks or reject that object/backend. All alternatives stay
out of ordinary service/native lanes and cannot bypass managed origin binding.

Validation order:

1. Authenticate and enforce actor/project action. Decode bounded requests with closed
   shapes and no mutation. Import validates JSONC limits, mount shapes and token grammar
   before policy; apply existing `${` diagnostics and deterministic bounded pointers.
2. Launch verifies the exact private managed job/publication/profile, CPU dev, restart
   and immutable replay binding. Accept the retained original policy for profiles
   without mounts and the new version only when enabled. No policy reinterpretation.
3. For a well-formed new managed launch, test the qualified runtime gate before any
   volume lookup, quota reservation, provisioning, credential issue or VM allocation.
   No broker means the existing 409. This gate also covers managed resume; ordinary
   chroot, console logs and provider connection metadata are not evidence of qualification.
4. Check selection completeness and projected count, then exact ownership and backend
   profiles. Under durable fences, recheck provider state, conflicts, quota and mutation
   authority before any effect. Resolve replay before quota consumption. Standalone
   volume CRUD does not require the broker, but requires its own qualified backend.
5. In a qualified private guest before sessions/readiness or data grants/attach, verify
   workload/session identities, cwd and all target paths. Guest-dependent failure is a
   terminal instance receipt, not a late HTTP error on the admitted request.

| Status | Stable code | Meaning |
| --- | --- | --- |
| 401 | Existing auth failure | Missing/invalid token. |
| 403 | `volume_forbidden` | Authenticated actor lacks required action for own/current project. |
| 404 | `volume_not_found` | Absent or not owned/visible, including cross-project and other-user IDs; not an ownership oracle. |
| 422 | `devcontainer_invalid` | Malformed mount shape, syntax or missing required field. |
| 422 | `devcontainer_unsupported` | Substitution or unsupported option/field; existing pointers and redaction. |
| 422 | `devcontainer_policy_denied` | Forbidden mount type, unsafe target/overlap, more than eight; selectors on a disallowed lane use the same policy error. |
| 422 | `volume_invalid` | Malformed volume request, missing/extra selector alias, duplicate volume or nonpositive/non-integer size. |
| 409 | `devcontainer_runtime_unavailable` | Exact otherwise-valid managed request without qualified runtime. |
| 409 | `devcontainer_binding_invalid` / `devcontainer_conflict` | Bad managed binding / conflicting instance replay. |
| 409 | `volume_conflict` / `volume_attached` | Conflicting volume replay or verified incompatible custody / attachment or retained reservation conflicts. |
| 413 | `volume_size_limit` | A new volume exceeds 100 GiB. Does not resize or disqualify an existing volume of greater size. |
| 403 | `volume_quota_exceeded` | Definite OpenStack project count or total quota denial at preflight or provider call. |
| 503 | `volume_backend_unavailable` | Backend unqualified or authoritative usage, provider identity, capability or fencing cannot be proved. |

Keep the existing devcontainer diagnostic envelope for converter and binding errors;
use structured `detail.code` for volume API errors. Return quotas with safe
`backend`, `dimension`, `limit`, `used`, and `requested` where authoritative. After
202, report the stable code on the authorized operation receipt, e.g.
`devcontainer_policy_denied` for guest target refusal or `volume_attach_failed` for
proved mount/attachment failure. An indeterminate effect is `volume_reconcile_required`,
not safe to replay. Do not echo provider exceptions, paths supplied by another user,
unknown field names or keys; use known field pointers and positions when available.

## Record, quota and provider binding

- Volume: Hub UUID, backend, exact original `owner_user_id`/`project_id`, name, origin
  `existing|hub-created`, size in GiB, original request/digest when Hub-created, state
  `provisioning|available|deleting|deleted|error|reconcile_required`, backend identity,
  operation generation and timestamps. Cinder binds exact provider volume ID and
  immutable custody proof; Manila binds project share ID, subdirectory identity/path,
  quota reservation, and CephX identity family, never a secret key.
- Attachment: volume/instance UUID, sealed alias, target, `ro|rw`, desired and observed
  state, provider attachment/device identity or scoped CephX grant ID and generation,
  operation ID, lease/fence epoch, timestamps and last safe code. Keep one current
  selection row per instance/volume; preserve previous operation outcomes for recovery.
- Store durable effect intents before issuing provider operations. Enforce unique
  provider object identity across Hub records, exact owner filters, and immutable owner,
  provider binding and scope. No volume is an instance-owned child with cascade delete.

Preflight aggregate **all** Hub-created selectors by backend and dimension before any
allocation; include in-flight reservations and count one volume and its requested GiB.
Cinder uses authoritative OpenStack project volume/gigabyte limits and applicable type
limits, usage and backend enforcement. When combining usage with pending reservations,
count provider-reserved/allocated entries once. A definitive racing provider rejection
is quota denial, not a reason to create a smaller object or retry behind the user's back.

For Manila, ordinary share-count/GiB quotas count the share, not its subdirectories.
Reserve the share once under project Manila quota. Require an OpenStack-operator-backed
quota authority to expose the project's **logical** dev volume count and GiB entitlement
within that share, bounded by its allocated capacity. Atomically reserve count and
bytes against that authoritative entitlement; apply and verify a hard CephFS directory
quota at provisioning. A plain directory, assumed share count, or Hub-chosen default
is not an implementation of this requirement. Every writer to the quota scope must
participate in the authority or be fenced out. A deployment without this contract
refuses Manila creates; no second share per volume or hidden fallback. Charge debits
through provider-confirmed delete/absence, including retained failed-launch volumes.
Do not re-charge an existing admitted provider volume on attach.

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
| Stop/shelve | Quiesce workload and sessions, flush writes, unmount and detach/revoke; prove absence before `suspended`. Hold logical reservations and the sealed desired plan. No other VM steals a stopped writer's slot. |
| Resume | Rerun authority, guest target and provider checks; reacquire physical attachment/grants for the same IDs and modes. No new config read, substitution, fallback volume, format or quota re-charge. |
| Instance delete | Quiesce and prove exact unmount/detach/revocation, then release reservations. Proceed with existing authorized boot/upper cleanup only when safe. Preserve both origins of volume and content. |
| Failure | Roll back exact acquired attachments in reverse order. Definite clean rollback may release slots for failed initial launch; failed resume retains its suspended plan. Unknown evidence holds affected slots, blocks conflicting operations and records reconciliation. |
| Volume delete | Separately authorized explicit request only; reject any active, pending, suspended or uncertain attachment with 409 `volume_attached`. Fence concurrent selection, verify provider absence of attachments and grants, delete only the exact volume/subdirectory, and confirm absence before tombstone/quota release. |

Reconcile against exact provider observations, using verified identities and operation
markers; no blind POST, attach or delete after a timeout. For Cinder cross-check Nova
and Cinder's attachment identities, single-attach state and `delete_on_termination=false`.
Block delete on unexplained attachments; do not detach unknown foreign resources. For
Manila prove revocation/session fencing, not merely that the Hub stopped tracking a VM.
If a mount cannot be cleanly unmounted, block readiness/settlement; do not count a lazy
unmount or revoke-in-progress as absent. Preserve recoverable receipts across restart.

A Hub-created volume that materialized before launch failed is still an owned volume:
show its ID and status in inventory and the terminal safe receipt. Do not delete it on
rollback, instance delete, timeout or TTL. Proved pre-create absence can release a
reservation; uncertain allocation retains intent until reconciled. A reconciler may
finish a confirmed explicit delete, never invent one. Manila delete touches only the
verified subdirectory and its grants, not the project share. Cinder data disks never
inherit boot-volume deletion. Resume and reconciler never attach an unselected resource.

## Guest mount boundary and secrets

Mount into the verified workload overlay **inside the guest**, not the carrier, host,
builder or base layer. Run a trusted bootstrap mount helper with no untrusted shell
interpolation. Resolve the non-root workload and session accounts as in M52-01/02;
use only the verified workload account's canonical home, not `$HOME`, `remoteUser`
or config metadata. A missing, ambiguous, root-like or protected home cannot grant
additional targets. Protect both the workload and session readiness boundaries.

Reuse the native `_valid_mount_path` lexical baseline: canonical absolute POSIX,
no root, `.` or `..`, repeated/empty separators, trailing slash or `/dev`, `/proc`,
`/sys` subtree. Add the managed UTF-8 1,024-byte limit, prohibit NUL/control,
backslash and `:` (reserved by the CLI grammar), and apply managed path policy before
any guest check. Use the existing safe `run volume intent has an invalid name` and
`run volume intent has an invalid target` reasons for corresponding lexical refusals.
Only a **strict** descendant of the fixed roots or the verified home is allowed; compare path components,
not string prefixes. Reject `/`, `/dev`, `/proc`, `/sys`, `/run`, `/etc`, `/root`,
`/tmp`, `/var/lib/cloud` and trusted identity, bootstrap/agent/control paths and their
ancestor/descendant intersections, even under a claimed home. Reject equal/nested
mount targets and any target equal to or above the verified workspace cwd. Keep baked
cwd and mountpoint precedence explicit; never hide required workspace/runtime files.

Before exposing a workload, pin the overlay root and traverse descriptor-relative
with kernel-enforced no-follow/no-escape (including magic links). Require an existing
empty real directory, with no unexpected mount or substitutions in the path. Do not
create/chown it or traverse storage mounted by another intent. Check real components
and mount identities again before publication; bind by verified target handle in a
private, non-propagating mount namespace while workload/sessions are quiescent. Protect
mountpoint ancestry against rename/replacement by untrusted processes while in use;
refuse targets where the runner cannot enforce this. Persist the target intent, not a
host path or transient FD; verify afresh on resume. Check accessible search permissions
under the intended guest identities. Mount with `nodev,nosuid,noexec`; expose no raw
device or privileged mount/remount interfaces. Exclude these mounts from capture and
any commit or image output, including during stop; writable upper remains independent.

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
verify equivalent isolation for enrolled existing directories. No shared writable key,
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

## Open questions and qualification

- Owner must decide the confined SSH/console broker and its trusted guest delivery,
  confinement and identity evidence. This change chooses no broker and leaves the gate.
- Cloud operator/owner must approve the Manila quota authority, single-share binding,
  enrollment evidence, namespace/OSD isolation and grant-session fencing capabilities.
- Cloud operator/owner must confirm the Cinder RO/microversion/provider support and
  isolated provisioning and enrollment custody for each allowed volume type.
- Owner must authorize deployed Afterglow dashboard integration and exact live budget:
  project, test users, volumes, VMs, retention/deletion actions and cleanup evidence.

Do not start managed live proof without the qualified broker, prerequisite M4/M5.1
clearance and explicit scoped cloud/VM approval. Local contract tests or backend-only
checks cannot establish managed attachment. Prove writes, RO denial, concurrency,
reattach and explicit cleanup through approved deployed product paths with the exact
build/instance/volume identities and observed outcomes. Neither a ready boot, baked
workspace nor upper survival is sufficient; GATE-05 and FINAL-03 still require M52-05.
