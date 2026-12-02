# Import a pinned Dev Container Dockerfile on Hub

This opt-in path builds a private `linux/amd64` image job from an allow-listed HTTPS Git repository at an exact 40-character commit. It is not Dev Containers compatibility, Docker orchestration, a local checkout, a workspace sync, or a production launch mode. A completed import publishes an image; it does not allocate or start a VM.

## Example

The files in [`examples/devcontainer-dockerfile`](../examples/devcontainer-dockerfile/) form a fixture for the **root of a separate repository**. They are not discoverable as a devcontainer inside the Palimpsest repository. The example creates a non-root account and `/workspace`, copies in `hello.txt`, and declares its own workload command in the Dockerfile. The repository's `excluded-sentinel.txt` should not enter the build tar. The example does not run unless you deliberately submit an authorized build to a configured Hub. Set `REPO_URL`, `COMMIT`, and `REQUEST_ID` to your allowed fixture repository, exact commit SHA, and request UUID:

```sh
palimpsest image git-build --devcontainer --repo-url "$REPO_URL" \
  --revision "$COMMIT" --request-id "$REQUEST_ID" \
  --name baked-dev-workspace --os-family alpine --os-version 3.22
palimpsest image git-job "$JOB_ID"
```

`JOB_ID` is the UUID from the first receipt. Add `--registered` only for an already linked GitHub repository accessible to your GitHub identity. To select a config, add `--devcontainer-path .devcontainer/devcontainer.json`. Otherwise the Hub tries `.devcontainer/devcontainer.json`, `.devcontainer.json`, then an unambiguous `.devcontainer/<one-level-name>/devcontainer.json`. Selection is case-exact. No overlay or fallback after an invalid candidate. `--dockerfile-path` and `--context-subdir` are prohibited in import mode, even if they equal their ordinary defaults. Reuse the same request UUID only for the same descriptor and principal.

## Supported settings

| Field | Contract |
| --- | --- |
| `name` | Private profile display label, 1–128 UTF-8 bytes; not the image, VM or account name. |
| `build.dockerfile`, `build.context`, `build.args`, `build.target` | Dockerfile and context paths resolve separately from the config directory. Context defaults to `.` there. A leading `${localWorkspaceFolder}` denotes the pinned checkout root, never the host. Literal string args (maximum 64, excluding `BUILDKIT_*`) and a literal target reach the existing worker. Legacy `dockerFile`/`context` are allowed instead of the modern path pair, not in combination. |
| `workspaceFolder` | Canonical absolute work directory outside protected runtime paths. Omit to use OCI `WORKDIR`; empty or `/` in the OCI config selects `/workspace`. The future guest runtime must verify a real, existing searchable directory. The Dockerfile must deliberately create and populate it. |
| `containerUser`, `remoteUser` | Existing non-root account name or nonzero decimal UID, no group override. Workload defaults to OCI `USER`; root or missing OCI `USER` needs an explicit non-root override. Session defaults to the effective workload user. Hub admission checks selector syntax only; any future runtime must resolve and verify the actual guest credentials. No account mutation or sudo. |
| `containerEnv`, `remoteEnv` | Literal, non-secret environment maps (maximum 64 entries each). Runtime defaults, then permitted OCI env, then `containerEnv` apply to workload and readiness. `remoteEnv` overlays that map for managed sessions only; null removes a permitted key from sessions. |
| `forwardPorts` | Omit or set `[]`. No forwarding is allowed in this lane. |
| `mounts` | Available only in opt-in converter policy v2. Up to eight distinct named `type=volume` intents. Policy v1 refuses the field even when empty. `workspaceMount` is always refused. |
| `$schema`, `customizations` | A valid absolute schema URI and `{}` respectively are ignored with notices. No URI fetch or extensions. |

Config env names must match `[A-Za-z_][A-Za-z0-9_]*`. Managed projection limits names to 128 bytes and refuses malformed entries or duplicate OCI names. Config may not set or remove `HOME`, `USER`, `LOGNAME`, `SHELL`, `PATH`, `ENV`, `BASH_ENV`, `PYTHONPATH`, `PYTHONHOME`, `PROMPT_COMMAND`, `SHELLOPTS`, `BASHOPTS`, `PS4`, `GLIBC_TUNABLES`, `NODE_OPTIONS`, `PERL5OPT`, `RUBYOPT`, `PYTHONSTARTUP`, `IFS`, `TMPDIR`, or names beginning `PALIMPSEST_`, `LD_`, `DYLD_`, `SSH_`, `MALLOC_`, `GIT_`, or `BASH_FUNC_`. These names are filtered from OCI env **except** verified image `PATH`, which reaches workload and session. The combined workload and session environment has a 16 KiB UTF-8 byte budget. The Hub checks the budget at config admission using runtime defaults, then checks again with the actual OCI environment during projection. A qualified runtime may impose tighter boot limits. Ordinary builds and instance env validation keep their existing behavior. Explicit native command/readiness args are not devcontainer settings; OCI argv remains the workload default. The profile does not inject a keepalive or run a login shell probe.

The parser accepts strict UTF-8 JSON with line/block comments, not a BOM, duplicate keys, trailing commas or non-JSON numbers. Limits: 64 KiB input, depth 16, 1,024 values plus keys, 128 members per container, 128 bytes per key, 4,096 bytes per string. No substitutions anywhere in accepted settings except the leading build-path token. Selected files must be regular files on real checkout directories. Paths cannot escape through parents or links.

## Managed data-volume declarations

The Hub API setting `PALIMPSEST_HUB_DEVCONTAINER_VOLUME_POLICY_ENABLED` defaults to
`false`. Enabling it affects new imports only and does not enable VM or volume access.
Previously admitted jobs retain their original policy seal. A policy v2 example:

```json
{
  "build": {"dockerfile": "Dockerfile"},
  "mounts": [
    "type=volume,source=cache,target=/workspaces/cache,readonly",
    {"type": "volume", "source": "scratch", "target": "/mnt/scratch"}
  ]
}
```

`readonly` is a bare token in strings and a boolean Palimpsest extension in objects;
omitting it requests read-write access. No binds, anonymous volumes, arbitrary options,
substitution, duplicate aliases, or equal or nested targets. Each mount must be strictly
below `/workspaces`, `/mnt`, `/data`, `/opt`, `/srv`, or the verified `containerUser`
home. `/home` is not a blanket allowlist. The future guest runtime must verify the
actual home and mountpoints, and cannot grant a separate session UID access to a new
`0700` workload-owned data root. No mount may cover the workspace.

The source config is excluded from the build context. Normalized mount intents stay in
the private job profile; exact creator job detail exposes only `source`, `target`, and
`readonly`. The worker, image manifest and public publication do not receive them.

**No backup.** Keep your own data copies outside this service. The launch request
can express an exact mount-alias map through `POST /v1/instances` (`volumes`) or
`palimpsest instance create --lifecycle dev --image-job-id JOB --volumes-json JSON`
(plus the normal instance arguments):

```json
{
  "cache": {"volume_id": "4e359e82-6be6-47c0-ada1-8c26a3bb422b"},
  "scratch": {"create": {"backend": "cinder", "name": "work-cache", "size_gib": 20}}
}
```

Use exactly one selector per sealed alias. Select by ID, never by label; create sizes
are integers from 1 to 100 GiB. You cannot override targets or modes in the launch
request. Optional repeatable `--volume NAME:/guest/path[:ro]` asserts the full sealed
mount set before launch submission; it does not select storage. This syntax does not
allocate anything yet: a well-formed managed launch still returns 409
`devcontainer_runtime_unavailable` before volume, quota, or credential work. Manila
create additionally needs an approved project count rule. No provider-backed volume
list, inspect, delete or standalone create endpoint is available.

Hub `DELETE /v1/instances/{id}` rejects all query parameters and any request body
with 422 `volume_invalid`. There is no Hub cascade flag. Local volume management
and local `rm --volumes` and `compose down --volumes` are separate and unchanged.

## Ignore and custody boundaries

Before checkout, the Hub bounds Git tree size and entry count and admits only regular files, symlinks, and submodule entries. It never initializes submodules and rejects escaping links after checkout. It validates the config before packing. A context symlink resolving into an excluded input is refused. The Hub applies the selected Dockerfile's `.dockerignore` sibling if present, otherwise the context-root `.dockerignore`, plus context-root `.plmignore`. The two files share the 64 KiB rule-byte input budget and the Git packer's rule, matching-work, member and archive limits. They use the Hub's bounded Git ignore grammar; negation (`!`), `**`, backslashes, `[^` and `[!` bracket expressions, and `..` path components are refused. `.git`, recognized config candidates and the context-root `.dockerignore` are not in the tar. The original config, env overrides and annotation values do not reach the worker or publication. A guest `/.plmignore` for commit/capture is separate and is not installed from these source rules. No capture is introduced here.

Linked and unlinked imports share the managed Git context retention policy. The Hub releases a job's context references after 30 days in a terminal state. It only deletes the context bytes once no other durable reference needs them. Expiry does not delete the job receipt or published image.

The worker checks the exact verified **final image config**. Presence of `devcontainer.metadata` fails the accepted job with `status: "error"` and `error_code: "devcontainer_image_metadata"`, even for an empty value or one inherited from the base. This can consume a build without publishing anything. Choose a compatible unlabeled base. This is a terminal job receipt, not the initial admission HTTP response; authenticated job reads return HTTP 200 and `git-job` exits nonzero for the managed failure.

## Actual refusal examples

[`examples/devcontainer-unsupported`](../examples/devcontainer-unsupported/) contains a source fixture rejected before queueing. Diagnostics use JSON Pointers and positions when available and omit untrusted names and values. The response has up to 32 ordered diagnostics plus a `truncated` flag.

| Input | Result |
| --- | --- |
| `postCreateCommand: []`, `features: {}`, or `mounts: []` with policy v1 | HTTP 422 `devcontainer_policy_denied`: `Field is denied in the managed CPU development lane`. Hooks and Features stay denied in both policies. |
| `forwardPorts: [8080]` | HTTP 422 `devcontainer_policy_denied`: `TCP forwarding is disabled in this lane`. |
| `forwardPorts: ["8080"]` | HTTP 422 `devcontainer_invalid`: `Expected at most 16 distinct integer TCP ports from 1024 to 65535`. Shape is validated first. |
| `remoteEnv` contains a host-environment token | HTTP 422 `devcontainer_unsupported`: `Variable substitution is not supported`, with pointer `/remoteEnv`. |
| Trailing comma | HTTP 422 `devcontainer_invalid`: `Trailing commas are not accepted`. |
| Multiple fallback configs | HTTP 422 `devcontainer_ambiguous`: `Select one exact devcontainer config path`. |
| A competing native build option | HTTP 422 `devcontainer_conflict`: `Native build inputs cannot override devcontainer import`. |
| Changed admitted UUID descriptor | HTTP 409 `devcontainer_conflict`: `Request ID is already bound to another descriptor`. |
| Select a managed publication as an extension base | HTTP 409: `Managed devcontainer publications cannot be extended`. |
| Select a managed publication as any migration input | HTTP 409 `managed-publication-input`. A managed-only membership does not authorize ordinary publication of its payload. |
| Exact otherwise-valid dev launch | HTTP 409 `devcontainer_runtime_unavailable`: `No qualified confined managed SSH and console runtime is configured`. |

Other unsupported inputs include registry `image`, Compose, raw build/run flags, host requirements, tool extensions, secrets, UID sync, lifecycle hooks and port publishing/attributes. Use an ordinary explicit Hub registry or Dockerfile operation when appropriate; it is a separate lane, not a fallback for a managed image job.

## Runtime and qualification status

Managed launch and resume **fail closed**. Hub's ordinary chroot and connection address do not constitute qualified access into the managed workload. Managed images cannot launch as a service/production instance, through the operator-native selector, by implicit job matching on the layer stack, or by cloning a managed source instance. Ordinary lanes remain separate. No managed SSH, console, TCP forwarding, data attachment, backup or provider cleanup operates through this import. The intended instance-private upper is not a selectable volume.

Before any managed runtime qualifies, it must resolve both workload and session selectors against the guest's account database. It must reject missing or ambiguous accounts, reject resolved UID 0 (including aliases such as `toor`) and primary GID 0, and launch only under the verified credentials. Neither an accepted name nor a nonzero-looking selector proves the actual guest identity.

The remaining runtime work needs a qualified CPU boot envelope, a confined owner-authenticated SSH/console broker with pinned guest identity, no forwarding, guest account/cwd checks and persistent profile binding across stop/resume. M52-03 needs separately approved build, VM, attach and retention evidence on the deployed Afterglow dashboard. M52-05 still needs operator qualification of Cinder/Manila custody, fencing, read-only enforcement, lineage and quota, then scoped live verification. Neither an isolated build nor local tests satisfy either gate.
