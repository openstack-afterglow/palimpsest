## ADDED Requirements

### Requirement: Select only explicitly authorized volumes for the managed VM

The Hub SHALL require a fresh authorized human project writer and exact private managed job binding. Every sealed mount source SHALL map to exactly one explicit caller selector: an existing owner-visible volume UUID or a Hub create descriptor with backend, name and size in GiB. The Hub SHALL bind both the actor and exact normalized request to the receipt, prohibit targets or modes in the selectors, and admit at most eight distinct volumes per VM. It SHALL NOT resolve labels as IDs, expose another principal's volume, infer ownership by project membership, inherit volume attachments from another VM, or attach a volume on import or discovery.

For existing Cinder IDs, the Hub SHALL verify exact provider ID, caller project and provider `user_id`, an available non-bootable single-attach volume without attachments, and supported filesystem. For Manila it SHALL verify an existing owned subdirectory record and exact configured project share. It SHALL record provider provenance on first use and require no separate registration. A backend that cannot fence competing provider operations SHALL NOT attach a volume. In particular, ordinary project members SHALL NOT be able to create/read Manila rules or keys for the share or bypass Cinder attachment fencing via direct APIs.

The CLI SHALL reuse the existing logical name and `NAME:/guest/path[:ro]` grammar for optional launch assertions against the immutable creator-owned mount summary. An assertion SHALL NOT provide or replace a selector, target or mode. Existing local volume operations and their identities remain separate from Hub operations.

#### Scenario: Existing by ID requires exact owner and project

- **GIVEN** eligible existing Cinder and Manila volume IDs owned by the caller, a different user in the same project, or a different project
- **WHEN** a caller with project write selects an ID for an exact managed launch
- **THEN** first selection succeeds without enrollment only for the exact owner and only after positive custody checks
- **AND** absent, other-user and cross-project IDs return 404 `volume_not_found`; launch authorization failures keep the existing project-writer 403.

#### Scenario: The launch must bind all names within eight distinct slots

- **WHEN** a launch supplies one selector per sealed alias, resolves each to a different volume and uses at most eight slots
- **THEN** the selections are eligible after all other checks
- **AND** after shape and binding checks, more than eight returns 422 `devcontainer_policy_denied` before alias matching; missing/extra aliases or duplicate IDs return 422 `volume_invalid` before the runtime gate. No invalid request reserves quota or allocates storage.

#### Scenario: Replay cannot create or attach again

- **GIVEN** a still-authorized launch was admitted with both an existing volume and a create descriptor
- **WHEN** the same caller replays the same request UUID and descriptor
- **THEN** the Hub returns the original receipt and does not create, attach or charge again
- **AND** changing a selector with that UUID conflicts rather than replacing a volume.

#### Scenario: Local syntax does not override the sealed profile

- **GIVEN** a profile seals `cache.v1` at `/workspaces/cache` as RO
- **WHEN** a caller supplies `--volume cache.v1:/workspaces/cache:ro` and an explicit ID selector for `cache.v1`
- **THEN** the CLI accepts the assertion and submits only the selector to the launch API
- **AND** an assertion with another target or mode fails; the assertion alone cannot choose storage.

### Requirement: Provision under authoritative project count and space quotas

The Hub SHALL create Cinder block volumes and Manila CephFS volume subdirectories through qualified backends in launch only. It SHALL record a new owned volume and enforce integer size from 1 through 100 GiB, regardless of greater provider availability. It SHALL use one project preflight and reservation for the boot volume plus all new data volumes before allocation and account for concurrent writers without double counting. Manila SHALL use one project share and one verified subdirectory per volume with a hard directory quota and path-scoped CephX access. Provider share count SHALL NOT stand in for the logical Manila volume count. Until an authoritative subdirectory count rule is approved and qualified, the Hub SHALL refuse Manila creation. Existing selection SHALL NOT charge the existing allocation again or enforce the create-only size cap.

#### Scenario: Cap Hub-created volume and report project quota separately

- **WHEN** an authorized caller requests a volume of exactly 100 GiB with capacity and quota available
- **THEN** the Hub can provision the owned volume with that size
- **AND** 101 GiB returns 413 `volume_size_limit`, nonpositive or non-integer input returns 422 `volume_invalid`, and a project count or total quota denial at preflight returns 409 `preflight_failed` with `failures[].check="quota"`.

#### Scenario: Boot and data share one preflight

- **GIVEN** project capacity can cover the requested boot volume or the requested Cinder data volumes alone, but not both
- **WHEN** a managed launch requests all of them
- **THEN** the Hub returns 409 `preflight_failed` with `failures[].check="quota"` and allocates none of them.

#### Scenario: Manila quota is not a count of shares

- **GIVEN** a project share exists but the deployment cannot prove authoritative subdirectory count/GiB admission and hard quota enforcement
- **WHEN** the owner asks the Hub to create a Manila volume
- **THEN** return 503 `volume_backend_unavailable` without creating a directory or allocating a second share.

### Requirement: Mount only verified targets with attachment-level access enforcement

The qualified runtime SHALL mount volumes only into the verified workload overlay in the guest. Targets SHALL be canonical absolute strict descendants of `/workspaces`, `/mnt`, `/data`, the verified non-root workload user's home, `/opt`, or `/srv`. An eligible home SHALL itself be a strict descendant of `/home` or a fixed root. The runtime SHALL reject `/home` itself, protected OS/runtime trees and any intersection with them, equal or nested targets, symlinks, targets that cover the verified workspace cwd, and paths that are not real empty directories under trusted custody. The Hub SHALL NOT use home environment, the session user, config-provided identity, or a host path to widen target scope. A failed target check SHALL prevent workload and developer readiness.

Cinder SHALL enforce single VM attachment regardless of mode. Manila SHALL allow at most one RW VM and multiple RO VMs at once, with separate path-scoped grants per attachment. `readonly` SHALL be enforced at the hypervisor/device attachment or storage authorization boundary as appropriate, as well as in the guest mount. The Hub SHALL NOT issue RW authority for a read-only attachment or fall back to a weaker backend or shared key. Credentials SHALL travel only over the qualified trusted guest channel and SHALL NOT appear in an API/CLI/dashboard response, bootstrap envelope, log or workload environment. Revoke and fence the exact Manila grant and its sessions on detach; rotate it on resume.

The trusted helper SHALL initialize ownership and permissions only on an empty Hub-created volume root at first RW attach, using the verified workload UID/GID. It SHALL NOT initialize an existing volume, a mountpoint, a nonempty root, or any RO attachment.

#### Scenario: Target allowlist uses verified path components

- **GIVEN** an overlay with valid empty directories below each fixed root and a verified non-root workload account with home `/home/dev`
- **WHEN** an owner explicitly selects volumes at those disjoint targets or `/home/dev/cache`
- **THEN** each otherwise-valid target is eligible
- **AND** `/data/../elsewhere` returns 422 `devcontainer_invalid`; `/mnt`, `/mnt-other/cache`, `/home`, `/usr/lib/cache` even under a claimed home, `/etc/cache`, a session-only home, a symlink escape, overlapping targets and a target covering the cwd are refused with `devcontainer_policy_denied` at the applicable validation stage, without readiness.

#### Scenario: A readonly attachment cannot write at either boundary

- **GIVEN** an owner explicitly requests `readonly` on a Cinder or Manila volume and the backend is qualified
- **WHEN** the instance mounts the volume and a write is attempted
- **THEN** guest writes fail and the provider attachment or authorization proves writes are unavailable even without trusting guest mount flags
- **AND** no RW grant or unsupported RO fallback is used.

#### Scenario: First RW attachment initializes only a new root

- **GIVEN** an empty Hub-created root with no initialization receipt
- **WHEN** the trusted helper first attaches it RW for a verified workload user
- **THEN** it sets the root's owner/mode for that user and records completion before exposing the mount
- **AND** existing volumes, nonempty roots and RO attachments are not modified.

#### Scenario: Cinder is always single attach

- **GIVEN** a Cinder volume has a live or retained logical reservation to one VM
- **WHEN** a second VM requests it even in RO mode
- **THEN** exactly one reservation survives and the conflicting admission returns 409 `volume_attached` without a second attachment.

#### Scenario: Manila accepts several readers but only one writer

- **GIVEN** one VM has an RW reservation on a Manila volume
- **WHEN** two more VMs request it in RO mode and a fourth requests RW
- **THEN** both RO requests are eligible without widening their rights and the competing RW request returns 409 `volume_attached`
- **AND** concurrent attempts for the originally free RW slot cannot both win; revoking one RO grant does not revoke the other reader or the writer.

### Requirement: Reattach sealed selections and preserve data on instance settlement

The Hub SHALL disable idle auto-shelve for volume-bound instances and SHALL NOT use a lifecycle Trust or guest push report as authority to quiesce or detach. Manual stop/shelve SHALL prove quiesce, flush/unmount and physical detach or session fencing; reservations remain sealed while stopped. Resume SHALL reattach the same volumes and modes and verify all mounts before readiness. Instance delete SHALL preserve both data-volume origins and SHALL NOT require guest cooperation: verify every data attachment has delete-on-termination false before server deletion, then verify Nova server and Cinder attachment absence and exact Manila grant revocation, MDS session eviction and OSD-client fencing before releasing reservations. No failed launch, expiry, retry, or rollback SHALL silently delete allocated data volumes. Reconciliation SHALL use durable exact effect intents and treat unknown outcomes as held, never as absence.

#### Scenario: Resume retains data and rotates only the affected grants

- **GIVEN** an authorized developer writes a sentinel to an attached data volume
- **WHEN** the instance stops or shelves and resumes
- **THEN** the stopped attachment is physically detached or revoked and fenced while its logical reservation remains
- **AND** the same ID and mode reattach with the expected content, a fresh Manila grant where applicable, and no new volume creation or format.

#### Scenario: Idle timer cannot shelve a volume-bound instance

- **GIVEN** a volume-bound development instance is idle beyond the normal threshold
- **WHEN** the lifecycle worker observes the timeout
- **THEN** it performs no Trust-backed shelve or detach and reports auto-shelve disabled for that instance.

#### Scenario: Instance deletion preserves independent data volumes

- **GIVEN** a managed instance has existing and Hub-created data volumes with committed content and its guest is unavailable
- **WHEN** its owner deletes the instance
- **THEN** the Hub verifies safe attachment flags and completes using provider-only server/attachment absence and revocation/fencing proof
- **AND** both volume IDs and their committed data remain available for a separately selected eligible attachment.

#### Scenario: Failed launch preserves allocated data and exposes reconciliation

- **GIVEN** a launch created a volume and an attachment outcome became uncertain
- **WHEN** the operation fails
- **THEN** the Hub reconciles and cleans only its exact acquired attachments or holds uncertain reservations as `volume_reconcile_required`
- **AND** any allocated volume remains visible from the owned receipt and is not deleted automatically.

### Requirement: Delete a data volume only by separate authorized action

The Hub SHALL expose scoped list/show/delete surfaces and SHALL require exact fresh owner/project write authority and explicit volume deletion. Active, pending, suspended or uncertain attachments SHALL block deletion. Only confirmed absence of all conflicting reservations, provider attachments and grants, followed by verified backend deletion, SHALL finalize deletion and release quota. A Manila volume delete SHALL NOT delete the share or another subdirectory.

The Hub SHALL offer a separate audited operator cleanup action for a departed user's exact resource, requiring explicit destruction approval and the same absence checks. Verified external backend absence, after settling pending effects and fencing grants, SHALL tombstone the record as missing and release quota once; ambiguous or unauthorized reads SHALL NOT count as absence.

Hub instance DELETE SHALL reject all query parameters and any request body. It SHALL NOT offer a cascade flag; local `rm --volumes` and `compose down --volumes` SHALL be unchanged and SHALL NOT affect Hub storage.

#### Scenario: Explicit delete while attached refuses

- **WHEN** the owner requests volume deletion during attach, while attached, while stopped with a retained reservation, or with uncertain detachment
- **THEN** the Hub returns 409 `volume_attached` without a provider delete
- **AND** a later explicit request on the exact unattached volume is eligible and frees quota only after verified deletion.

#### Scenario: Hub instance delete has no volume cascade

- **WHEN** a caller supplies `--volumes` to Hub instance rm or sends any query parameter or request body on Hub instance DELETE
- **THEN** the CLI refuses the flag or the API returns 422 `volume_invalid`, without deleting the instance or volume
- **AND** normal Hub instance deletion still detaches and preserves independent volumes.

#### Scenario: Departed owner cleanup or proven absence settles quota once

- **GIVEN** an owner has departed and the exact volume has no conflicting reservation, attachment or grant
- **WHEN** an approved operator explicitly requests cleanup for that ID
- **THEN** the Hub audits the approval and releases quota only after exact provider absence is proved
- **AND** a proven external absence without a delete request settles as `missing`, while an inconclusive observation retains the debit and reconciliation state.

### Requirement: Disclose no backup and require actual managed attachment evidence

The Hub SHALL NOT back up or restore these volumes. CLI and dashboard SHALL display **No backup** and document user responsibility; machine-readable receipts SHALL use `backup: "none"`. M52-05 SHALL NOT be declared live-verified without the qualified managed broker and separately approved deployed product checks of exact attachment, access, retention and deletion. Neither a baked workspace nor the private upper counts as volume evidence. This change SHALL NOT weaken the managed `devcontainer_runtime_unavailable` refusal.

#### Scenario: No backup is visible before a volume is selected

- **WHEN** the owner uses the CLI or dashboard to create, select, list or show a volume
- **THEN** the interface displays **No backup** and makes the user's responsibility clear
- **AND** it offers no Hub backup or restore action and JSON exposes `backup: "none"`.
