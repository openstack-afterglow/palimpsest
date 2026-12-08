## ADDED Requirements

### Requirement: One SQL binding authorizes each native environment
The native SQL database SHALL hold one current binding per environment containing its preparation and credential generations, profile digest, project, user, share, export and manifest digest. Activation SHALL seed it; an already active ledger SHALL receive it only through an offline upgrade that verifies the exact activation qualification digest and every profile digest recorded by the activation receipt. Only an offline rotation receipt, which may change only the preparation and credential generations, or an offline manifest-binding receipt, which may change only the manifest digest and the resulting profile digest, SHALL supersede it. SQL admission and the Hub native principal SHALL read only this binding. A manifest-binding receipt SHALL name the exact published image identity, manifest digest and storage binding, readable by the bound identity in the bound project, and SHALL require a drained environment with no selected run grant. Activation SHALL NOT require a selected run grant, because imported preparations carry no certificate validity evidence and cannot receive run grants before rotation; native admission still requires a selected eligible run grant.

#### Scenario: Admission after rotation
- **WHEN** a rotation receipt has superseded the binding
- **THEN** SQL admission accepts the new profile digest and refuses the previous one

#### Scenario: Rotation document changes identity or image
- **WHEN** a rotation document changes the project, user, share, export or manifest digest
- **THEN** the rotation is refused and the binding is unchanged

#### Scenario: Manifest binding names an unreadable image
- **WHEN** a manifest-binding document names an image the bound identity cannot read in the bound project, or a selected run grant exists
- **THEN** the binding is refused and unchanged

### Requirement: Activated environments rotate preparation generations offline
The Hub SHALL provide an offline, operator-audited procedure that registers a new preparation generation, consisting of a CA pair, a worker leaf signed by it and a credential generation for the same worker identity, without repeating activation. It SHALL require the all-controller maintenance barrier, a named native operator login, provider readback of the worker identity, and an old generation with no operation, effect, HOLD, retained, creating, resuming or deleting row, with any old error or deleted rows marked historical only with provider-absence evidence, and with the old grant and linked cleanup grants closed. It SHALL record an immutable receipt, preserve old rows, record CA and leaf validity, and supersede the binding only after the receipt commits. Rotation SHALL NOT clear a HOLD. A new CPU canary SHALL precede GPU work in the new generation.

#### Scenario: Credential renewal before expiry
- **WHEN** the operator renews the CA and worker leaf for a drained activated environment with reviewed evidence
- **THEN** the new pins become current, old rows remain unchanged and native create uses the new pins

#### Scenario: Rotation refused while work is bound
- **WHEN** an operation, effect, HOLD, retained instance, unresolved error row or open grant still references the old generation
- **THEN** the rotation is refused without changing the binding or any pin

#### Scenario: Old leaf already expired with held work
- **WHEN** the old leaf or CA expired while work is held
- **THEN** the operator reconciles the HOLD with a terminal outcome backed by provider evidence independent of worker TLS, may authorize exact cleanup with a cleanup-only grant, and only then rotates

#### Scenario: Interrupted rotation
- **WHEN** the rotation is interrupted before its receipt commits
- **THEN** the old binding stays current and a replay with the same receipt identity either completes exactly or refuses a different document

### Requirement: Run grants fit the bound credential validity
Native run grant registration and selection SHALL refuse unless `max(expires_unix + 48 h, cleanup_expires_unix)` is strictly before both the worker leaf and CA expiry recorded for the bound generation. Missing validity evidence SHALL refuse run grants. A cleanup-only grant is exactly a linked grant whose actions are only `cleanup` and which names `cleanup_of_grant_id`; such grants never create and SHALL NOT be subject to credential validity. Every other grant SHALL be treated as a run grant. Create-time CA and leaf checks SHALL use the same strict comparison.

#### Scenario: Grant outlives the worker leaf
- **WHEN** an operator registers or selects a run grant whose cleanup deadline is not before the leaf expiry
- **THEN** the routine refuses, names the limiting certificate and changes no usage or selection

#### Scenario: Late create window crosses the 48-hour floor
- **WHEN** the run grant's expiry plus 48 hours is not before the leaf or CA expiry
- **THEN** registration and selection are refused even if the cleanup deadline is earlier

#### Scenario: Generation without validity evidence
- **WHEN** the bound generation predates recorded validity
- **THEN** run grant registration and selection are refused until the generation is rotated

#### Scenario: Cleanup-only grant after leaf expiry
- **WHEN** an operator registers a linked cleanup-only grant for held work after the leaf expired
- **THEN** the credential validity rule does not refuse it and the existing cleanup checks apply

#### Scenario: Grant inside credential validity
- **WHEN** the floor is strictly before both expiries
- **THEN** registration and selection proceed under the existing checks
