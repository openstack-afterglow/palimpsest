## 1. Discovery and field contract (M52-01)

- [x] 1.1 Owner decisions on CPU dev access, non-root identities, lifecycle, Features, labels, ports and the qualifying dashboard were answered on 2026-11-30 (see `design.md` "Owner decisions"); selectable volumes moved to roadmap item M52-05 by an owner-approved amendment. Do not start M52 implementation while the M4/M5.1 prerequisites are blocked.
- [ ] 1.2 Implement bounded JSONC parsing and explicit snapshot discovery, canonical relative resolution, no-follow path admission and stable diagnostics. Cover disabled and ambiguous inputs, all field classes, old/new path syntax and policy precedence.

## 2. Conversion and VM binding (M52-02)

- [ ] 2.1 Implement the pure converter and profile-to-OCI precedence projection, including the **new** runtime-env validation and bootstrap changes (reserved-key filtering except an image-supplied `PATH`, key cap, duplicate-key failure) in `hub/src/palimpsest_hub/services/instances.py` `validate_runtime` and `instance_bootstrap.py`. Preserve existing native command/readiness selection and add no cwd, user, env or port-mapping overrides. Use exact normalized descriptors and deterministic encodings; reject unsafe or competing input before execution.
- [ ] 2.2 Integrate pinned Git, bounded context packing and the existing Dockerfile worker. Keep build and capture `.plmignore` semantics distinct, seal private provenance and enforce replay scope. Refuse verified output carrying `devcontainer.metadata` with the terminal job code before publication.
- [ ] 2.3 Bind the exact job, publication and profile to explicit dev admission and the retained instance. Validate actual boot-envelope limits, workload/session identity and cwd (including the guest-side check that the default `/workspace` exists); implement confined, owner-authenticated SSH and console entry. Port forwarding is off in this lane: non-empty `forwardPorts` returns `devcontainer_policy_denied`. Preserve stop/resume and explicit deletion behavior; reject service, bypass selectors and implicit storage attachment.
- [ ] 2.4 Wire CLI, SDK and Hub API to the same import/launch, connection, diagnostic and replay semantics, with the Hub `/app` dashboard as a parity surface only; the qualifying dashboard is the deployed Afterglow dashboard (separate cross-repo authorization required). Keep normal build and service paths unchanged.

## 3. Verification (M52-03)

- [ ] 3.1 Exercise pinned upstream fixture bytes and labeled positive/syntax-corrected derivatives. Test `${` rejection in names and string values after decoding, including `remoteEnv`, incomplete/extra tokens, and the single leading path token exception. Verify parser bounds, stable diagnostics, repeatability, scope, ignore and retention. Check accepted admission → terminal `devcontainer_image_metadata`, cross-client reporting and no publication/launch.
- [ ] 3.2 Obtain separate live approval with reviewed SHA, scoped resources, limits and cleanup. Through the product API and the deployed Afterglow dashboard (no M4-15 claim; Hub `/app` does not qualify) prove pinned config → build → private publication → fresh dev VM → SSH and console into the baked workspace; verify dev/service refusal, ignore effects, allowed access, and same-VM preservation on stop/shelve and resume. Record exact runtime evidence and establish owned-resource absence or approved retention.

## 4. Documentation and GATE (M52-04)

- [ ] 4.1 Document supported/unsupported examples, actual errors and failure boundaries, context/guest ignore differences, precedence, access, forwarding and persistence. Call out deliberate trailing-comma refusal, workload cwd and image command behavior, config exclusion from the tar, and final-image metadata refusal after an already accepted build. Update architecture, CLI/API/dashboard contracts, changelog and handoff during implementation.
- [ ] 4.2 Obtain independent review and apply the roadmap GATE. The selectable-volume clause is tracked by roadmap item M52-05, which the stage gate and the final roadmap still require. Record exact checks, qualification, failures and cleanup; design or portable checks are not live proof.
