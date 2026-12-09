## ADDED Requirements

### Requirement: Activated environments rotate the worker package offline
The Hub SHALL provide an offline, operator-audited procedure that installs the reviewed `palimpsest_local` package of the deployed Hub release on the enrolled worker. The procedure SHALL then register a new preparation generation that differs from the current one only in `package_sha256`, `source_package_sha256` and `rotated_from`.

It SHALL require all of the following:
- the all-controller maintenance barrier;
- a named native operator login;
- provider readback of the worker identity;
- SSH pinned to the enrolled host keys and key;
- the TLS rotation drain rules;
- an unchanged credential generation and unchanged TLS pins;
- an unchanged runtime script.

The installed package SHALL equal the reviewed digest before any worker contact. The worker service SHALL be restarted and verified to serve the recorded leaf with client authentication before evidence is written. The procedure SHALL record an immutable `rotate-package` receipt, preserve old rows and supersede the binding only after the receipt commits.

#### Scenario: Hub image upgrade followed by package rotation
- **WHEN** the operator rotates the worker package to the measured package of the deployed Hub image for a drained environment
- **THEN** the new preparation pins that package, the credential generation and TLS pins stay unchanged, and run grants for the new package become registrable

#### Scenario: Local package differs from the reviewed digest
- **WHEN** the operator installation's package archive differs from the reviewed digest, equals the current pin, or the runtime script changed
- **THEN** the procedure refuses before any provider or worker contact

#### Scenario: Swap fails
- **WHEN** the worker package swap fails before activation
- **THEN** the service keeps running unchanged; after activation, any failure leaves the service stopped with its journal and prior copy, and no evidence or SQL generation is written

#### Scenario: Package rotation changes credentials or TLS
- **WHEN** a package rotation document changes the credential generation or TLS pins, reuses the current package, or names a different previous package
- **THEN** the rotation is refused and the binding is unchanged
