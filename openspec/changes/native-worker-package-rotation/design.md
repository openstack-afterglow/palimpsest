# Worker package rotation for activated native environments

## Evidence

- **Grant package check:** `NativeCloud.run` calls `_grant` (`nova_native_cloud.py:2778` at `b1c36fd6`) before the preparation `source_digest` check (`:2799`). `_grant` refuses any non-cleanup action when `package_archive()` differs from the grant `source_package_sha256` (`:1384-1386`), and `_check_time` repeats the comparison (`:1409-1411`).
- **Grant registration:** binds `source_package_sha256` to the preparation evidence (`native_state_grants.py:217-243`).
- **SQL runtime:** projects `worker_package_sha256` from the preparation evidence (`native_state_runtime.py:709-721`).
- **Measured package archives:** worker preparation `a3211d5b…`; images 0.3.36 `56a4375c…`, 0.3.41 `895b7b69…`, 0.3.42 `50b7fad3…`. The operator's 0.3.42 uv installation also measures `50b7fad3…`.
- **Production layout:** the preparation uses the environment-root layout (`/var/lib/palimpsest-cloud/native-<marker>`, unit `palimpsest-native-<marker>.service`). Its runtime script hash equals the current `nova_ceph_boot.py`.

## Decisions

1. **A separate rotation kind, not a TLS rotation variant.**
   - The package rotation keeps the credential generation, so Kolla custody and the staged credential directory do not change. Only `preparation_generation` changes in the profile.
   - TLS rotation still requires a new credential generation and new pins.
2. **One routine template.**
   - Both routines share identity, receipt replay, drain, profile and digest logic.
   - Only the payload checks, schema, field count and receipt action differ.
3. **The local package is the package that gets installed.**
   - The operator runs the command from the same release as the Hub image and passes the digest measured inside that image. Any difference refuses before contact.
   - Nothing downloads or rebuilds packages on the worker.
4. **Swap before restart, guarded by the drain.**
   - The worker swap needs a predecessor match, and the drained environment has no client.
   - A failure before the swap leaves the service running and unchanged. A failure after it stops the service and leaves the journal and prior copy for operator review. There is no automatic rollback.
5. **No runtime or layout change.**
   - A changed `nova_ceph_boot.py` would invalidate `runtime_sha256` and the carrier manifest pin, so it refuses.
   - The generation-directory layout keys the remote path and unit name to the package and also refuses.
   - Both cases need fresh enrollment.
6. **Routine upgrade path.** `schema upgrade-rotation` reinstalls only the rotation routines. It requires `custody_mode='sql_active'`, the current schema version and the binding table. Tables and rows do not change.

## Risks

- **Interrupted swap:** a stopped worker service blocks native work until the operator restores or completes the swap. The journal records the step reached.
- **Every image upgrade needs a rotation:** later Hub upgrades that change `palimpsest_local` require another package rotation. The install guide documents this order.
