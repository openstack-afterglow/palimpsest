## ADDED Requirements

### Requirement: Static credentials are installed privately by Kolla
The Kolla role SHALL render approved static native credentials from `passwords.yml` into private controller-local files, with exact generation binding. API credential files SHALL be mode 0600, owned by the API UID/GID and available through a read-only API-only bind. No native credential value SHALL be in container environment, API projections or logs. Worker TLS server and host publisher keys SHALL remain outside API reach. Native SHALL default inactive and reject missing, mismatched or unsafe inputs. Standalone operator preparation SHALL remain usable without Hub SQL or Kolla.

#### Scenario: Key generation, installation and strict host verification
- **WHEN** an operator prepares a Hub environment with an approved credential generation
- **THEN** the operator provisions material outside API startup, Kolla installs exact matching API inputs on every controller and Hub uses recorded worker pins for strict host verification
- **AND** wrong permissions, a mismatched key, a changed host pin or the legacy writable bind blocks effects without printing secret bytes.
- **AND** preparation-worker TLS server keys are staged only on the designated preparer and delivered to the worker; CA/server material beyond the 30-day/7-day maxima or within 48 hours of expiry blocks new admission, and generation rotation waits for all bound runs and effects to settle.
- **AND** the offline material administrator signs the leaf; the preparer cannot access the CA signing key or API secrets.

#### Scenario: Operator prepares a standalone environment
- **WHEN** an operator runs the local `cloud env up` and `cloud native prepare` workflow without Kolla or Hub SQL
- **THEN** the private single-host lock, ledger, key generation and host-key verification still work
- **AND** an imported environment has a durable handoff tombstone which both current and 0.3.34 standalone CLI versions refuse to mutate; legacy runtime grants and worker key copies are removed from the runnable tree.
- **AND** standalone preparation rejects SQL grant schema and recovery versions before effects.

### Requirement: Native authority and finite grant spending are transactional
Hub native API operations SHALL use the canonical instance and resume tables, including the native run journal, and associated environment, resource, approval and operation tables in the dedicated `palimpsest_native` MariaDB database as their only mutable native authority. The original general-Hub instance and resume tables, including `journal_json`, SHALL remain unchanged as historical import evidence, never authority or dual-write targets. Exact create and resume request identities SHALL remain bound to the original caller, target and intent. Cleanup SHALL be exact-owned and idempotent. One durable fenced owner per environment SHALL control effects, and one monotonic charge per eligible run SHALL be committed against the exact locked grant before effects. Denials with no accepted charge, exactly replayed requests and retained resumes SHALL NOT allocate a second run. Deletion or failure SHALL NOT refund a committed charge. Fresh original actor, source/risk, deadline, publication and provider checks SHALL still apply.

#### Scenario: Replicas compete for a last grant unit
- **WHEN** two API replicas independently attempt to use the last unit and a third retries the original request
- **THEN** at most one attempt spends the unit and owns execution
- **AND** exact retry returns only its original intent and a changed digest or caller cannot reuse it.

#### Scenario: Resume uses the original allocation
- **WHEN** an original caller requests the eligible retained resume through a different replica
- **THEN** the Hub proves the same suspended VM, approved source, sealed grant and original deadline and records a separate immutable resume intent
- **AND** no new VM, credential expiry extension or duplicate Nova resume is permitted.

#### Scenario: An instance already has a lifecycle operation
- **WHEN** a caller repeats DELETE while the instance is creating, deleting or resuming
- **THEN** the API returns HTTP 409 without a second effect; an already deleted instance returns the recorded projection.

#### Scenario: Admission also protects a published image
- **WHEN** create admits a native launch that pins runtime blobs and requires a migration or composition audit
- **THEN** one guarded MariaDB transaction commits the native intent, blob references and applicable audit together, or none is committed
- **AND** a missing commit acknowledgement does not authorize dispatch.

### Requirement: Operator approvals and SQL privileges are separate from runtime
The API SHALL use a dedicated native SQL credential, with read access to approved bindings and only guarded runtime transitions; shared Hub and worker accounts SHALL have no native authority. Only the separate operator account SHALL register/select approvals, preparations and pins, record suspension/revocation, perform import or administratively release HOLD. An immutable grant and receipt SHALL be committed together; selection SHALL require the relevant drain and SHALL NOT alter prior runs. Recovery approvals SHALL bind a versioned digest of exact history and preparation evidence, revalidated at registration.

#### Scenario: A grant is revoked during an operation
- **WHEN** an operator appends an audited revocation or suspension
- **THEN** the transaction that prepares each subsequent effect observes the grant gate and rejects admission, resume and non-cleanup effects
- **AND** exact authorized cleanup remains possible inside its sealed cleanup window, with any previously armed effect still requiring reconciliation.

#### Scenario: General Hub and native accounts share a MariaDB cluster
- **WHEN** general Hub and worker accounts have broad rights in the general Hub database
- **THEN** the separate native database grants them no native state or procedure access
- **AND** the native API uses guarded, scoped routines rather than direct cross-schema writes.

### Requirement: Native uncertainty remains fenced without a shared filesystem
The Hub SHALL commit an exact one-shot effect intent before possible provider mutation and preserve a durable owner, effect and settlement fence through crashes, cancellations, database failures and ambiguous acknowledgements. Expiry or a missing callback SHALL NOT authorize takeover, redispatch or replay. Reconciliation SHALL require audited exact evidence of original actor/process termination and outcome before clearing HOLD. Incomplete evidence SHALL retain HOLD. Terminal API state and release SHALL commit together, with no external effect at release.

#### Scenario: Crash between provider call and receipt
- **WHEN** a provider mutation may have succeeded but its SQL checkpoint is unacknowledged
- **THEN** the environment remains blocking on the durable owner/effect intent across replicas and restart
- **AND** an operator may inspect the exact resource but may not repeat or clear the effect on timeout alone.

#### Scenario: Settlement SQL acknowledgement is lost
- **WHEN** the execution path stops after staging settlement or loses acknowledgement of the terminal SQL commit
- **THEN** a fresh authoritative read of the complete matching terminal receipt is required to prove release
- **AND** a missing, stale or partial receipt does not authorize mutation.

#### Scenario: Provider returns an ID while SQL is unavailable
- **WHEN** a provider returns an exact assigned ID and SQL cannot record the response
- **THEN** a bounded secret-free, private fsynced local receipt may supply evidence only through audited reconciliation and exact provider readback
- **AND** the receipt never grants authority or clears HOLD by itself.
- **AND** the bind is controller-specific, writable only by the API among Hub services, and disjoint from credentials and publication.
- **AND** its storage uses verified encrypted CephFS or Ceph RBD, and the executor checks the pinned mount identity before dispatch.
- **AND** a HOLD release records the individually authenticated operator, exact evidence references and before/after state in an immutable receipt; release evidence and local response receipts stay in custody for at least 90 days.

#### Scenario: Writer fails over during gating or replay
- **WHEN** ProxySQL changes the single Galera writer
- **THEN** gating transactions write each mutable gating anchor, and replay/receipt queries use causal writer reads
- **AND** only a confirmed rollback allows bounded SQL-only retry; an unknown commit never permits dispatch.

### Requirement: Restrict native credential and result custody
Per-run client and SSH private keys SHALL be short-lived and ephemeral; they SHALL NOT be stored in Hub SQL or regenerated by another executor. Secret provider keys and raw diagnostics SHALL NOT enter SQL. Any persisted sensitive run evidence SHALL be field-allowlisted and encrypted using the Hub authenticated-encryption mechanism with a separate Kolla key, versioned envelope and identity-bound purpose. Namespace isolation, fixed-IP tunnel restrictions, explicit revocation and exact resource absence checks SHALL remain enforced.

#### Scenario: A different controller reads a completed run
- **WHEN** another replica examines a native run for authorized lifecycle use
- **THEN** it uses safe or authenticated persisted evidence without reading the first controller's private files or recreating credentials
- **AND** decrypt/binding failure blocks effects and public output never includes credentials or private inputs.
- **AND** envelope version and key ID are authenticated, and retired keys are only eligible for recorded pre-cutover field versions.

### Requirement: Native state cutover and downgrade fail closed
The upgrade SHALL bootstrap additive SQL structures under drained writers, import exact file and SQL evidence with nondecreasing cumulative grant floors, and require an activation receipt before enabling native. Unresolved or conflicting provenance SHALL never become available for new allocations. The deployment SHALL prevent simultaneous old and new native writers and SHALL refuse active downgrade. After new effects, rollback SHALL disable native or reconcile with a compatible SQL writer, not reopen the file ledger. Any paired restore SHALL preserve exact provider effects and spend floors. Activation SHALL require qualified three-replica behavior and the configured publication root, immutable namespace binding and environment share/export to agree.

#### Scenario: Legacy state contains a sentinel or a larger historical spend
- **WHEN** an offline import finds a pending settlement, an unconfirmed effect or a larger SQL spend in a deleted run
- **THEN** the importer preserves blocking evidence and never imports a lower cumulative spend
- **AND** mismatched or missing evidence does not silently become an empty grant or active environment.

#### Scenario: Regular deploy invokes automatic bootstrap
- **WHEN** Kolla deploys or upgrades the Hub
- **THEN** automatic bootstrap does not run native schema, import or activation steps
- **AND** the explicit offline path refuses if native is enabled or an API container is running, and preserves original legacy journal bytes.

#### Scenario: Hub starts without active native schema
- **WHEN** the native schema is missing, inactive, unavailable or on an unsupported engine such as SQLite
- **THEN** all native endpoints including list/get return HTTP 503 without legacy fallback
- **AND** ordinary Hub readiness is unaffected by native availability.

#### Scenario: Legacy database-copy tool encounters native state
- **WHEN** the copy tool sees active or populated native state, or cannot prove native state is empty on both sides
- **THEN** it refuses before destination bootstrap or writes rather than copying an incomplete native installation.

#### Scenario: Legacy writer points at activated SQL
- **WHEN** deployment attempts to enable a legacy file-backed writer after SQL activation
- **THEN** the deployment denies it before it can call a provider or modify native state
- **AND** the publication tree and old/new evidence remain intact for explicit reconciliation.
