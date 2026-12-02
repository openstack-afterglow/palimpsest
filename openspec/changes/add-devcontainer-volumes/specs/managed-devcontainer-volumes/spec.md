## ADDED Requirements

### Requirement: Select only explicitly authorized volumes for the managed VM

The Hub SHALL require a fresh authorized human project writer and exact private managed job binding. Every sealed mount source SHALL map to exactly one explicit caller selector: an existing owner-visible volume UUID or a Hub create descriptor with backend, name and size in GiB. The Hub SHALL bind both the actor and exact normalized request to the receipt, prohibit targets or modes in the selectors, and admit at most eight distinct volumes per VM. It SHALL NOT resolve labels as IDs, expose another principal's volume, infer ownership by project membership, inherit volume attachments from another VM, or attach a volume on import or discovery.

The CLI SHALL reuse the existing logical name and `NAME:/guest/path[:ro]` grammar for optional launch assertions against the immutable creator-owned mount summary. An assertion SHALL NOT provide or replace a selector, target or mode. Existing local volume operations and their identities remain separate from Hub operations.

#### Scenario: Existing by ID requires exact owner and project

- **GIVEN** verified enrolled Cinder and Manila volume IDs belonging to the current user/project, another user in that project, or a different project
- **WHEN** a caller with project write selects an ID for an exact managed launch
- **THEN** only IDs belonging to the exact current user/project are eligible and still require positive provider custody proof
- **AND** absent, other-user and cross-project IDs return 404 `volume_not_found`; a caller lacking project write returns 403 `volume_forbidden` before lookup.

#### Scenario: The launch must bind all names within eight distinct slots

- **WHEN** a launch supplies one selector per sealed alias, resolves each to a different volume and uses at most eight slots
- **THEN** the selections are eligible after all other checks
- **AND** missing/extra aliases or duplicate IDs return 422 `volume_invalid`, more than eight returns 422 `devcontainer_policy_denied`, and no invalid request reserves quota or allocates storage.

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

The Hub SHALL support Cinder block volumes and Manila CephFS volume subdirectories through qualified backends, both for explicit standalone creation and creation in launch. The Hub SHALL record a new owned volume and enforce integer size from 1 through 100 GiB, regardless of greater provider availability. It SHALL preflight all new volumes against the relevant OpenStack project count and total quota, accounting for reservations and concurrent writers. Manila SHALL use one project share and one verified subdirectory per volume with a hard directory quota and path-scoped CephX access. Provider share count alone SHALL NOT stand in for the authoritative logical Manila volume count. Missing or indeterminate quota or enforcement SHALL fail closed. Existing volume selection SHALL NOT charge that existing allocation again or enforce the Hub's create-only size cap.

#### Scenario: Cap Hub-created volume and report project quota separately

- **WHEN** an authorized caller requests a volume of exactly 100 GiB with capacity and quota available
- **THEN** the Hub can provision the owned volume with that size
- **AND** 101 GiB returns 413 `volume_size_limit`, nonpositive or non-integer input returns 422 `volume_invalid`, and a definite project count or total quota denial returns 403 `volume_quota_exceeded`.

#### Scenario: Manila quota is not a count of shares

- **GIVEN** a project share exists but the deployment cannot prove authoritative subdirectory count/GiB admission and hard quota enforcement
- **WHEN** the owner asks the Hub to create a Manila volume
- **THEN** return 503 `volume_backend_unavailable` without creating a directory or allocating a second share.

### Requirement: Mount only verified targets with attachment-level access enforcement

The qualified runtime SHALL mount volumes only into the verified workload overlay in the guest. Targets SHALL be canonical absolute strict descendants of `/workspaces`, `/mnt`, `/data`, the verified non-root workload user's home, `/opt`, or `/srv`. The runtime SHALL reject unsafe or reserved intersections, equal or nested targets, symlinks, targets that cover the verified workspace cwd, and paths that are not real empty directories under trusted custody. The Hub SHALL NOT use home environment, the session user, config-provided identity, or a host path to widen target scope. A failed target check SHALL prevent workload and developer readiness.

Cinder SHALL enforce single VM attachment regardless of mode. Manila SHALL allow at most one RW VM and multiple RO VMs at once, with separate path-scoped grants per attachment. `readonly` SHALL be enforced at the hypervisor/device attachment or storage authorization boundary as appropriate, as well as in the guest mount. The Hub SHALL NOT issue RW authority for a read-only attachment or fall back to a weaker backend or shared key. Credentials SHALL travel only over the qualified trusted guest channel and SHALL NOT appear in an API/CLI/dashboard response, bootstrap envelope, log or workload environment. Revoke and fence the exact Manila grant and its sessions on detach; rotate it on resume.

#### Scenario: Target allowlist uses verified path components

- **GIVEN** an overlay with valid empty directories below each fixed root and a verified non-root workload account with home `/home/dev`
- **WHEN** an owner explicitly selects volumes at those disjoint targets or `/home/dev/cache`
- **THEN** each otherwise-valid target is eligible
- **AND** `/mnt`, `/mnt-other/cache`, `/data/../elsewhere`, `/etc/cache`, a session-only home, a symlink escape, overlapping targets and a target covering the cwd are refused with `devcontainer_policy_denied` at the applicable validation stage, without readiness.

#### Scenario: A readonly attachment cannot write at either boundary

- **GIVEN** an owner explicitly requests `readonly` on a Cinder or Manila volume and the backend is qualified
- **WHEN** the instance mounts the volume and a write is attempted
- **THEN** guest writes fail and the provider attachment or authorization proves writes are unavailable even without trusting guest mount flags
- **AND** no RW grant or unsupported RO fallback is used.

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

The Hub SHALL persist exact volume and mode reservations while stopped, prove quiesce/unmount and physical detach or session fencing, and reattach the same volumes and modes on resume. It SHALL verify all required mounts before reporting readiness. Instance delete SHALL detach, prove cleanup and preserve both existing and Hub-created data volumes under their original custody. No failed launch, expiry, retry, or rollback SHALL silently delete allocated data volumes. Reconciliation SHALL use durable exact effect intents and treat unknown outcomes as held, never as absence.

#### Scenario: Resume retains data and rotates only the affected grants

- **GIVEN** an authorized developer writes a sentinel to an attached data volume
- **WHEN** the instance stops or shelves and resumes
- **THEN** the stopped attachment is physically detached or revoked and fenced while its logical reservation remains
- **AND** the same ID and mode reattach with the expected content, a fresh Manila grant where applicable, and no new volume creation or format.

#### Scenario: Instance deletion preserves independent data volumes

- **GIVEN** a managed instance has an existing selected volume and a Hub-created data volume with content
- **WHEN** its owner deletes the instance
- **THEN** the Hub proves detach/revocation and releases the reservations without deleting either volume
- **AND** both IDs remain in owner inventory and their unchanged data can be observed through a separately selected eligible attachment.

#### Scenario: Failed launch preserves allocated data and exposes reconciliation

- **GIVEN** a launch created a volume and an attachment outcome became uncertain
- **WHEN** the operation fails
- **THEN** the Hub reconciles and cleans only its exact acquired attachments or holds uncertain reservations as `volume_reconcile_required`
- **AND** any allocated volume remains visible from the owned receipt and is not deleted automatically.

### Requirement: Delete a data volume only by separate authorized action

The Hub SHALL expose scoped create/list/show/delete surfaces and SHALL require exact fresh owner/project write authority and explicit volume deletion. Active, pending, suspended or uncertain attachments SHALL block deletion. Only confirmed absence of all conflicting reservations, provider attachments and grants, followed by verified backend deletion, SHALL finalize deletion and release quota. A Manila volume delete SHALL NOT delete the share or another subdirectory.

Hub instance deletion SHALL NOT offer a cascade flag or equivalent; local `rm --volumes` and `compose down --volumes` SHALL be unchanged and SHALL NOT affect Hub storage.

#### Scenario: Explicit delete while attached refuses

- **WHEN** the owner requests volume deletion during attach, while attached, while stopped with a retained reservation, or with uncertain detachment
- **THEN** the Hub returns 409 `volume_attached` without a provider delete
- **AND** a later explicit request on the exact unattached volume is eligible and frees quota only after verified deletion.

#### Scenario: Hub instance delete has no volume cascade

- **WHEN** a caller requests a local-style `--volumes` flag or equivalent option on Hub instance deletion
- **THEN** the Hub client/API refuses the option without deleting the instance or volume
- **AND** normal Hub instance deletion still detaches and preserves independent volumes.

### Requirement: Disclose no backup and require actual managed attachment evidence

The Hub SHALL NOT back up or restore these volumes. CLI and dashboard SHALL display **No backup** and document user responsibility; machine-readable receipts SHALL use `backup: "none"`. M52-05 SHALL NOT be declared live-verified without the qualified managed broker and separately approved deployed product checks of exact attachment, access, retention and deletion. Neither a baked workspace nor the private upper counts as volume evidence. This change SHALL NOT weaken the managed `devcontainer_runtime_unavailable` refusal.

#### Scenario: No backup is visible before a volume is selected

- **WHEN** the owner uses the CLI or dashboard to create, select, list or show a volume
- **THEN** the interface displays **No backup** and makes the user's responsibility clear
- **AND** it offers no Hub backup or restore action and JSON exposes `backup: "none"`.
