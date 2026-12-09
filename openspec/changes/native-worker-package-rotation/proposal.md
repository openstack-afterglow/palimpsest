## Why

After the 0.3.41/0.3.42 rollout, two production CPU canaries on the activated NI-01 environment were held before any provider effect. Both most likely stopped at the package check in `NativeCloud._grant` (`nova_native_cloud.py:1384-1386`). This is inferred: the background executor logs no exception text.

- **Package check:** every non-cleanup native action requires `package_archive()` of the executing Hub image to equal the grant `source_package_sha256`. SQL grant registration requires that value to equal the bound preparation's `source_package_sha256`, and `_check_time` repeats the check before every effect.
- **Measured mismatch:** the preparation recorded at enrollment pins the worker package `a3211d5b…`. The deployed images measure 0.3.36 `56a4375c…`, 0.3.41 `895b7b69…` and 0.3.42 `50b7fad3…`, so this preparation cannot run under any deployed image.
- **No repair path:** preparation rows are written only by the enrollment import and by the 0.3.41 TLS rotation. TLS rotation must change the credential generation and TLS pins, and it copies the package pins unchanged. An activated environment cannot follow a Hub image upgrade.

## What Changes

- **Operator command:** a new offline `palimpsest admin native rotate-worker-package` installs the operator installation's own `palimpsest_local` on the enrolled worker. It requires:
  - current proof of the all-controller barrier;
  - drained SQL preparation evidence;
  - a reviewed package digest, which must equal the local `package_archive()`;
  - the unchanged prepared runtime script and the environment-root worker layout.

  It reuses the journaled, predecessor-checked source swap and keeps a verified prior copy. It confirms the isolated interpreter's import origin, restarts the bootstrap service, verifies that the recorded leaf is served with client authentication, and writes private evidence.
- **SQL routine:** a new `palimpsest_native_rotate_package` routine is reached through the existing `rotate-preparation` command by evidence schema. It writes a new preparation generation that differs from the previous one only in `package_sha256`, `source_package_sha256` and `rotated_from`, keeps the credential generation and TLS pins, and writes a `rotate-package` receipt. It uses the same drain rules as TLS rotation. TLS rotation is unchanged, and both routines are generated from one template.
- **Schema command:** a new `schema upgrade-rotation` reinstalls the rotation routines on an active bound ledger. `upgrade-binding` refuses ledgers whose generation has already rotated.

## Capabilities

### Modified Capabilities

- `native-hub-state`: activated environments can rotate the worker package generation offline.

## Impact

- **Code:** `nova_native_cloud.py` (worker helpers shared with TLS rotation, plus the new command), `native_material.py` (CLI), `native_state_rotation.py` (routine template, package routine, routine upgrade) and `native_state_admin.py` (dispatch).
- **Release and rollout:** requires a Hub image release. After the rollout, each image upgrade that changes `palimpsest_local` requires a package rotation before new run grants.
- **Unchanged:** the TLS rotation contract, grant rules, admission, the Kolla role, custody layout and the schema version. No new table is added; stored routines are reinstalled.
