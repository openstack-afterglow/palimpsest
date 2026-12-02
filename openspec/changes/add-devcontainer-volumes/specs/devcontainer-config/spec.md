## MODIFIED Requirements

### Requirement: The converter admits a closed and explicit subset

A versioned pure converter SHALL map only `name`, the modern `build.dockerfile` and `build.context` pair or legacy `dockerFile` and `context` pair, literal `build.args` and `build.target`, `workspaceFolder`, `containerUser`, `remoteUser`, `containerEnv`, `remoteEnv`, an empty `forwardPorts` array, and (in the enabled volume-aware policy version) the bounded named `type=volume` subset of `mounts` under the design's field, precedence and size rules. Port forwarding policy remains off: a well-formed non-empty `forwardPorts` is refused with `devcontainer_policy_denied` after malformed values are refused with `devcontainer_invalid`. The converter SHALL return a deterministic typed plan or bounded structured refusals, not a partial executable plan. A valid `$schema` annotation and empty `customizations` are the only ignored fields and SHALL produce notices. All other fields, unsupported values and competing explicit native build inputs SHALL cause clear refusals consistently across CLI, SDK, API and dashboard. No import SHALL execute or accept lifecycle hooks, Features, Docker CLI/API or Compose behavior, image-label metadata, arbitrary mounts, privilege or network overrides, secret inputs, or browser IDE settings.

The converter SHALL seal accepted named mount intents in the private dev profile without resolving any resource, allocating, or passing volume settings to the build worker, OCI metadata or public receipt. No previous policy profile SHALL be reinterpreted as a volume-aware profile. `workspaceMount` remains denied on presence. The volume policy SHALL NOT grant host binds, sockets, tmpfs, arbitrary mount options or automatic attachments.

#### Scenario: Literal values project separately onto build and dev settings

- **WHEN** a valid configuration selects a Dockerfile/target and supplies different runtime and remote user/env settings
- **THEN** the build descriptor gets only typed build inputs
- **AND** the dev profile applies workload settings to workload/readiness and remote overlays only to managed developer sessions; these settings override permitted OCI defaults under runtime policy, not the native `command` or `readiness_argv` selections
- **AND** the instance request exposes no cwd, user, env, port-mapping, mount-target or mount-mode overrides.

#### Scenario: A recognized but unsupported setting cannot be masked

- **WHEN** an input supplies `postCreateCommand`, `features`, `workspaceMount`, `runArgs`, a nonempty tool customization, non-permitted port request, or an unknown field
- **THEN** the API reports a stable refusal with the known field pointer or, for an unknown/untrusted key, the nearest known parent and source position, without echoing that key or the value
- **AND** no override, generic confirmation or alternate client turns it into a successful conversion.

#### Scenario: Disabled volume policy still denies mounts

- **GIVEN** the volume-aware converter policy is disabled
- **WHEN** an otherwise-valid config supplies `mounts`, including `mounts: []`
- **THEN** the converter returns 422 `devcontainer_policy_denied` at `/mounts`, with no converted plan or queued build.

#### Scenario: Mount acceptance and denial matrix

- **GIVEN** the volume-aware converter is enabled and all other settings are valid
- **WHEN** `mounts` is omitted, `[]`, or an array of up to eight distinct named `type=volume` intents in the supported object or string forms with valid targets and optional `readonly`
- **THEN** the converter emits only the sealed declarative intents, defaulting omitted `readonly` to false, without provider calls
- **BUT WHEN** a well-formed element requests `bind`, a socket, `tmpfs`, a device or another type, or the config has more than eight intents
- **THEN** return 422 `devcontainer_policy_denied`
- **AND** return 422 `devcontainer_invalid` for malformed shape, missing source or nonboolean object `readonly`, and 422 `devcontainer_unsupported` for substitution or unsupported options. No partial plan is emitted.

#### Scenario: An annotation has no runtime effect

- **WHEN** an otherwise valid config includes an absolute `$schema` URI and `customizations: {}`
- **THEN** the caller receives explicit ignored notices and neither value is fetched, installed or passed to a worker or runtime.

### Requirement: A managed profile creates only an explicit development VM

The Hub SHALL require explicit `lifecycle=dev`, the exact managed job/publication/profile binding and the normal scoped CPU VM, key, network, image-integrity and quota checks before create. It SHALL refuse service/production and alternate selectors that bypass the binding. It SHALL keep supported settings out of the carrier and trusted bootstrap environment. Managed SSH and owner-authorized console sessions SHALL authenticate and enter the verified workspace overlay at the accepted cwd with the non-root session identity and scoped environment. Managed SSH and console sessions SHALL refuse client-requested local, remote and dynamic TCP forwarding in this lane. Stop/resume SHALL retain and reuse the same instance-private upper and sealed settings without rerunning conversion or importing an older VM. An eligible volume-aware launch SHALL attach only caller-selected volumes bound to the exact sealed mount intents; no mount intent alone SHALL allocate or attach storage.

In the absence of the qualified confined, owner-authenticated SSH/console runtime, the Hub SHALL retain HTTP 409 `devcontainer_runtime_unavailable` for an otherwise-valid managed launch, before provider allocation, quota reservation or credential issue. The same runtime prerequisite SHALL gate managed resume. Managed attachment SHALL NOT be live-verified while the broker is unavailable. Neither a provider state, ordinary chroot, baked workspace nor writable upper counts as volume evidence.

#### Scenario: Developer access reaches the new workspace

- **GIVEN** the selected completed private build and a qualified ready development instance
- **WHEN** its owner opens managed SSH or an authorized console session
- **THEN** the session runs inside the exact workload root with the selected cwd, effective non-root user and session-only overrides
- **AND** a provider running state, carrier login or console log alone is not successful developer access.

#### Scenario: A port request cannot expose a service

- **WHEN** a config supplies a well-formed non-empty `forwardPorts` array
- **THEN** the converter returns `devcontainer_policy_denied` and changes no provider rule or public listener
- **AND** a malformed value returns `devcontainer_invalid` and no `devcontainer_policy_denied`, and an empty array is accepted as requesting no forwards.

#### Scenario: A managed SSH session cannot forward a guest port

- **GIVEN** a ready managed dev VM
- **WHEN** the owner's managed SSH session requests `-L`, `-R` or `-D` TCP forwarding
- **THEN** the broker refuses the channel and no guest port is reachable from the client through the requested forward.

#### Scenario: Stop and resume preserve private work

- **GIVEN** edits in the writable root of a ready managed VM
- **WHEN** its owner stops or shelves it and then resumes the same VM
- **THEN** existing lifecycle checks restore the exact bound lower stack, writable data and profile
- **AND** the Hub does not fetch a fresh config, reformat the upper, execute hooks or attach any volume absent from the retained explicit selection.

#### Scenario: Absent broker leaves managed runtime fail-closed

- **GIVEN** no qualified confined owner SSH/console runtime is configured
- **WHEN** an owner submits an otherwise-valid managed launch with or without volume selectors, or requests managed resume
- **THEN** the Hub returns 409 `devcontainer_runtime_unavailable`
- **AND** it makes no provider allocation, quota reservation, credential issue or attach call and exposes no ordinary runtime fallback.
