# Registry profiles: native packages and Docker/OCI

Palimpsest separates three remote contracts:

- **Native project packages and BuildKit cache** use a `protocol = "palimpsest"` profile, its HTTPS `api_base`, and a project/package/action-bound package key. Current source passed isolated local acceptance, not deployed-cloud qualification.
- **Legacy Hub artifacts** (boot images, SquashFS runtime blocks and bundles) use `PALIMPSEST_URL` and the original Keystone token in `PALIMPSEST_TOKEN`. That token is not native package or BuildKit-cache write authority.
- **Docker/OCI registries** use a `protocol = "oci"` profile and Distribution `/v2` through Docker/Buildx, with Docker credentials.

Hub's native `/v1` API is not a Docker `/v2` registry. Configure its native profile explicitly; do not rely on a hostname to infer the protocol. The [project package contract](project-package-registry.md) records the design; this guide describes the consumer cutover in source. The [2026-10-02 candidate integration](development-handoff.md#candidate-integration--2026-10-02) records portable and Hub gates plus real BuildKit → native deferred push → byte-identical pull and remote exact-cache reuse over loopback HTTPS. That proof used synthetic Keystone and isolated SQLite; it does not qualify production identity policy, migrations, native VM execution or deployment.

## Upstream image source admission

Registry routing/authentication and source permission are separate. Before
Palimpsest's image-intake/runtime path acquires an upstream image or reuses a
retained upstream reference, the local operator selects exact sources in the
existing owner-only main configuration:

```text
${XDG_CONFIG_HOME:-~/.config}/palimpsest/config.toml
```

```toml
[image_sources]
schema_version = 1
publisher_policy = "registry-namespace"
rules = [
  { registry = "docker.io", namespace = "library", repository = "ubuntu" },
  { registry = "docker.io", namespace = "nvidia", repository = "cuda" },
]
```

Keep the directory owned and not shared-writable, and the file owned with mode
`0600`. Existing storage/Hub configuration stays in the same file; do not replace
it wholesale with this example. Missing or empty rules deny upstream images.
Unknown fields, malformed rules and unsafe/replaced files fail closed. Rules
are exact normalized registry/namespace/repository tuples, not prefix matches or
wildcards. `ubuntu:24.04` becomes `docker.io/library/ubuntu:24.04`;
`nvidia/cuda:TAG` becomes `docker.io/nvidia/cuda:TAG`. Neither rule allows another
namespace, `ubuntuevil`, `cuda-extra`, a nested repository or a lookalike host.
Add separate exact rules for the other repository examples in this guide.
For a registry that really has a root-level repository, use an explicit empty
namespace, for example `registry = "registry.k8s.io", namespace = "",
repository = "pause"`. This grants only that root repository, not a nested
namespace or prefix. It is an explicit source selector, not a claim that a
publisher namespace was independently verified.

`registry-namespace` is a deliberate namespace-based trust policy, not a
cryptographic signature, verified-vendor badge or proof of image contents.
Actual descriptor/digest/platform/OS validation remains separate. A configured
source does not authorize a VM, GPU, device, download budget or deployment.
Dockerfile FROM/frontend/image-copy/mount identities use Docker's canonical
defaults, not an ambient Palimpsest package-registry override.

The permanent cache receives this configured authority explicitly. A retained
pin or `pull --offline` does not bypass current source admission; local
import/inspect/retain/release do not invent registry access. Authenticated image
acquisition still requires verified OCI HTTPS and its separate routing/credential
profile. Native package credentials are not upstream image permission.

Retained registry/Docker-origin archives remain subject to current policy even
when selected by their archive/root/manifest digest. Docker-store adoption checks
permission before daemon inspection and cannot fall through to remote acquisition
after denial. Generic Docker passthrough commands are not a policy firewall;
subsequent Palimpsest runtime adoption still applies these checks. Explicit local
archive/layout inputs retain their local-artifact contract without fabricating a
verified upstream publisher identity.

Hub operators configure the same strict DTO through
`PALIMPSEST_HUB_IMAGE_SOURCE_POLICY`; Kolla exposes
`palimpsest_image_source_policy` with empty rules by default and passes it to both
API and build worker. The existing registry-host fence is an additional
restriction, never permission for every repository on that host. Workload input
cannot supply the operator policy. Source wiring is not evidence that a running
deployment has received the setting.

Jobs bind the admitted policy and digest immutably. A duplicate request may
retrieve its original receipt after operator reconfiguration; it does not
re-authorize execution or replace provenance. New admission, worker claim and
publication require current policy. Old queued jobs without a valid snapshot
fail closed rather than receiving invented permission.

Long-running direct workers recheck the operator's current local config over
their existing authenticated SSH pipes immediately before output links and
metadata commits, including after payload verification or fsync. Hub workers also
check current worker policy for recovered output publication. Revocation places
the job on durable HOLD, preserving any earlier committed prefix and refusing
automatic replay after policy restoration. A policy timeout is separate from
the bounded process-settlement allowance; uncertain child custody is retained,
not force-killed. No new network listener or credential is introduced.

## Profile configuration

Registry profiles are stored in:

```text
${XDG_CONFIG_HOME:-~/.config}/palimpsest/registries.toml
```

Palimpsest creates the directory with mode `0700` and the file with mode `0600`. The file is configuration only: credentials, tokens, passwords, private keys, and secret-bearing cache URLs are rejected.

The built-in `docker` profile points to `docker.io`, uses the `library` namespace for a one-component repository name, and is the default until another profile is selected.

```bash
palimpsest registry ls
palimpsest registry inspect docker

palimpsest registry add corp registry.example.com \
  --protocol oci --namespace platform --default

palimpsest registry use corp
palimpsest registry inspect
palimpsest registry rm corp
```

The CLI is the preferred writer because it validates and atomically replaces the file. The equivalent secret-free TOML shape is:

```toml
schema_version = 1
default = "corp"

[registries.docker]
endpoint = "docker.io"
protocol = "oci"
namespace = "library"

[registries.corp]
endpoint = "registry.example.com"
protocol = "oci"
namespace = "platform"
mirrors = ["mirror.registry.example.com"]
ca = ["/etc/palimpsest/certs/corp-ca.pem"]
plain_http = false
tls_skip_verify = false
cache_from = ["type=registry,ref=registry.example.com/cache/palimpsest"]
cache_to = ["type=registry,ref=registry.example.com/cache/palimpsest,mode=max"]
```

The built-in `docker` table must remain present with endpoint `docker.io` and namespace `library`.

`registry add --protocol oci|palimpsest` defaults to `oci`; old profiles without a protocol remain OCI profiles under `schema_version = 1`. Both protocols accept repeated `--ca` absolute paths. Native profiles require `--api-base HTTPS_URL` on exactly the same `host[:port]` authority as `endpoint`, with no credentials, query, fragment or ambiguous path. A native default namespace is optional but must be one lower-case repository component.

```bash
palimpsest registry add hub packages.example.invalid \
  --protocol palimpsest \
  --api-base https://packages.example.invalid/v1 \
  --namespace project-apps
```

```toml
[registries.hub]
endpoint = "packages.example.invalid"
protocol = "palimpsest"
api_base = "https://packages.example.invalid/v1"
namespace = "project-apps"
ca = ["/etc/palimpsest/certs/hub-ca.pem"]
```

Native HTTPS verifies the server with the system CA trust plus configured CA files, requires TLS 1.2 or newer, and refuses redirects. Native profiles reject `--mirror`, `--plain-http`, `--tls-skip-verify`, `--cache-from` and `--cache-to`; there is no insecure native mode.

OCI profiles additionally accept repeated `--mirror`, `--cache-from` and `--cache-to`, plus `--plain-http`, `--tls-skip-verify` and `--force`. Plain HTTP and TLS-skip are mutually exclusive. Profile and command-line Buildx cache definitions supplement mandatory native cache participation for OCI output builds in default native cache mode. Local cache mode rejects external cache definitions rather than combining them with host-only cache.

### Selection precedence

For an unqualified reference, profile selection is `--registry PROFILE`, then `PALIMPSEST_REGISTRY`, then the configured default. A fully qualified reference whose authority has no configured profile stays an ordinary Docker/OCI reference, exactly as before. That covers `pull`, `push`, `tag`, `image inspect`, `login`, `logout` and build tags. A configured authority must map to exactly one protocol; if it has more than one, the command fails rather than guessing. An explicit `--registry` must match a qualified reference's authority. If native aliases for one authority have different API bases, select an alias explicitly.

Endpoints are scheme-free `host[:port]` values; paths and embedded credentials are invalid. A positional login/logout server cannot be combined with `--registry`. If it names a configured profile or authority, that profile's protocol applies. Otherwise login/logout go to Docker as before. Native transport always needs a configured profile, because it needs the API base.

Reference completion follows Docker conventions. A missing tag becomes `latest`. Under the built-in profile, `alpine` resolves to `docker.io/library/alpine:latest`. Under the `corp` example above, `api:v1` resolves to `registry.example.com/platform/api:v1`.

Profiles do not rewrite Dockerfile `FROM` lines. Remote Dockerfile inputs must remain fully qualified and digest-pinned. Native references require `namespace/package:tag` or `namespace/package@sha256:...` (not both tag and digest); a configured default namespace completes a one-component package name.

## Native authentication, build and transfer

### Operator binding and secret-once key issuance

Before using `cloud.dmslab.re.kr/openstack-afterglow/test:v1`, configure the trusted public origin and bind `openstack-afterglow` to the **actual immutable Keystone project UUID**, then register the namespace with an original project-scoped member-or-above token carrying `packages:write`. Existing standard reader/member/manager roles include lower tiers: reader queries/downloads and lists/revokes only its own keys using its original Keystone token; member adds create/edit/publication and exact-own consumer cleanup; manager adds project management/removal and own-key issuance. Issuance requires manager-or-above and every requested action; no operation-specific Keystone roles are required. Bearer package keys cannot manage/revoke keys or consumers. Project manager/admin is not a system administrator. A display name, client header or familiar hostname is not a binding. This conditional example is not deployed-authority evidence. See the [capability matrix](project-package-registry.md#3-identity-and-authorization) and [Hub service settings](install.md#hub-service-settings).

Control calls use the original human project token (`X-Auth-Token`), never a package key:

1. Reader-or-above `GET /v1/projects/current` returns the original project and any registered namespace.
2. Member-or-above `PUT /v1/projects/{project_id}/namespace` registers the operator-configured alias (or the deterministic project namespace); it cannot rename/rebind an existing namespace.
3. Manager-or-above `POST /v1/projects/openstack-afterglow/keys` issues its own following exact-package key:

```json
{
  "name": "test-build-publish",
  "scope": {"packages": ["test"]},
  "actions": ["packages:read", "packages:write", "cache:read", "cache:write"],
  "expires_in_days": 30
}
```

The response contains public metadata under `key` and the complete credential under `secret` **once**; expiry is 1–90 days. Write actions do not require or grant matching read actions. CLI publication needs `packages:inventory` plus `packages:write`, while pull needs effective inventory plus `packages:read`. The example permits both transfer directions and mandatory online cache transfer; a publish-only key can instead request just inventory plus write. Keep the secret in approved secret handling, not argv, shell history, TOML, receipts or logs. List/revoke calls never recover it. Keys bind owner, project, exact packages and actions; every use intersects delegated actions with current owner capabilities and protected-principal policy. A package-only key cannot authorize an online build's mandatory cache.

### Credential-helper configuration and login

Native login requires an installed Docker credential helper configured in `${DOCKER_CONFIG:-$HOME/.docker}/config.json`. Lookup uses the exact key `api_base.rstrip('/') + '/projects/' + namespace`, then `credsStore`; it never falls back to host-only entries, `auths` or plaintext. In the conditional DMS Lab example, the native CLI uses the public gateway API base `https://cloud.dmslab.re.kr/api/v1/palimpsest/hub`. The gateway maps public `/api/v1/palimpsest/hub/projects/...` to upstream Hub `/v1/projects/...`; the client uses the API base directly, with no extra `/v1`. That allowlisted Afterglow key gateway is a separate dependency and has not been deployed.

```json
{
  "credHelpers": {
    "https://cloud.dmslab.re.kr/api/v1/palimpsest/hub/projects/openstack-afterglow": "osxkeychain"
  }
}
```

This requires `docker-credential-osxkeychain` on `PATH`; choose the installed helper appropriate to the host. Helpers run without a shell and receive secrets on stdin only; package-key and legacy-token environment variables are stripped from helper processes. Native login validates `/auth/me` before storing the key. `--username` is the key's public UUID, in canonical 32-hex or hyphenated form, not a Keystone username. `--namespace` on login/logout overrides the profile default.

```bash
# Only after the operator UUID binding, namespace registration, key issuance
# and deployment of the separate Afterglow key gateway.
palimpsest registry add dmslab cloud.dmslab.re.kr \
  --protocol palimpsest --api-base https://cloud.dmslab.re.kr/api/v1/palimpsest/hub \
  --namespace openstack-afterglow

# PUBLIC_KEY_UUID is public metadata; inject PACKAGE_KEY_SECRET securely.
printf '%s\n' "$PACKAGE_KEY_SECRET" | palimpsest login --registry dmslab \
  --namespace openstack-afterglow --username "$PUBLIC_KEY_UUID" --password-stdin
unset PACKAGE_KEY_SECRET

# Dockerfile remote bases/frontend must already be digest-pinned.
palimpsest build . --frontend dockerfile -f Dockerfile \
  --registry dmslab --tag cloud.dmslab.re.kr/openstack-afterglow/test:v1 \
  --output ./test.oci.tar
palimpsest push cloud.dmslab.re.kr/openstack-afterglow/test:v1 --registry dmslab
palimpsest pull cloud.dmslab.re.kr/openstack-afterglow/test:v1 \
  --registry dmslab --output ./test-pulled.oci.tar

palimpsest logout --registry dmslab --namespace openstack-afterglow
```

Logout erases only that helper entry; revoke the key through the member control API to invalidate it server-side. For ephemeral automation the native client can use `PALIMPSEST_PACKAGE_KEY` instead of helper lookup; it is checked through `/auth/me`, is not persisted, and never substitutes `PALIMPSEST_TOKEN`. Login itself still requires the helper and stdin/prompt.

### Local typed receipts, not Docker images

Native builds export `type=oci`, freeze verified archive bytes, and write owner-only (`0600`) `palimpsest-local-package-reference-v1` receipts under `state/package-references/<sha256(canonical-reference)>.json`. Retained archives live at `state/package-artifacts/<archive-digest-hex>.oci.tar`; successful build records remain at `builds/<build-id>/record.json`. Receipts bind authority/API base, namespace/package, root digest, archive digest/size, package type and available project/build/publication identity. They are separate from SquashFS runtime-layer tags and Docker's image store. Later push re-snapshots and checks the recorded identities; a later cache-upload or publication failure does not erase a valid native export/receipt.

Native `push --input PATH` accepts a regular OCI-layout tar archive or layout directory instead of a build receipt. Use `--manifest sha256:...` to select a root when the index has several roots. Archive input preserves transport bytes; directory input creates a deterministic archive without rewriting OCI blobs. Push requires a tag and uses compare-and-set publication. Pull accepts a tag or digest, resolves a tag once, downloads the original archive and checks digest, size and the selected graph before publication to `--output PATH`. Its default destination is `state/package-artifacts/<sha256(canonical-reference)>.oci.tar`, and its receipt uses the immutable digest reference.

Native tags name one current immutable root, not one version per architecture.
To keep selecting an amd64 publication after a tag moves, pull by the root
digest from its amd64 publication receipt and check that receipt's `platforms`.
`run` on a retained native package reference cannot override its bound root
with `--manifest`; use an explicit local archive path to intentionally select
another root from a multi-root archive.

Native transfers preserve the complete selected graph and reject `--all-tags` and `--platform`. Native builds permit multiple tags only for one exact namespace/package and reject `--load` and Docker cache exporters. `build --push` publishes through the native package API after export/cache refresh, not Buildx `type=registry`. Native pull never runs `docker load`; native `tag` is rejected. Docker inventory, inspect/history/save/load/remove and generic passthrough remain Docker operations, not native package inventory.

The dependency-free client can verify raw and gzip OCI layers on its Python 3.11+ floor. Zstd OCI layer DiffID verification specifically requires Python 3.14's `compression.zstd`; older interpreters fail closed rather than skipping verification. The Hub's separate zstd dependency does not remove this client-side limitation.

## OCI authentication and Docker-compatible image commands

OCI profiles reuse Docker's existing configuration and credential helpers from `DOCKER_CONFIG`, or `~/.docker` when unset. Credentials are not copied into registry profiles or build receipts.

```bash
# Interactive login to the selected profile.
palimpsest login --registry corp

# Non-interactive login without placing the password in argv or shell history.
printf '%s\n' "$REGISTRY_PASSWORD" | \
  palimpsest login --registry corp --username ci-user --password-stdin

palimpsest logout --registry corp
```

For OCI profiles and unconfigured authorities, the following commands pass through Docker's exit status and terminal streams:

```bash
palimpsest pull alpine:3.20
palimpsest pull api:v1 --registry corp --platform linux/amd64

palimpsest tag local-api:dev api:v1 --registry corp
palimpsest push api:v1 --registry corp

palimpsest images --digests
palimpsest images --filter reference='registry.example.com/platform/*'
palimpsest image inspect api:v1 --registry corp

palimpsest image history registry.example.com/platform/api:v1
palimpsest image save registry.example.com/platform/api:v1 --output ./api.tar
palimpsest image load --input ./api.tar
palimpsest image rm registry.example.com/platform/api:v1
```

Top-level `history`, `rmi`, `save` and `load` alias their `image` forms. On OCI profiles, `pull`, `push`, `tag`, `login` and `logout` retain Docker behavior. `images` and `image inspect|history|rm|save|load` remain Docker-only. Other `palimpsest image` subcommands (`ls`, `pull`, `push`, `verify`, `import`) retain their legacy Hub boot-image meaning.

For Docker commands that do not yet have a first-class Palimpsest spelling, use the generic passthrough:

```bash
palimpsest docker version
palimpsest docker image ls --digests
```

The passthrough uses the same existing `DOCKER_CONFIG`/`~/.docker` directory and runs without a shell. It does not apply Palimpsest registry-profile reference completion; pass Docker the exact reference you want. To prevent credential leakage or configuration bypass, a Docker-global `--config` option before the subcommand and all `docker login -p|--password` forms are rejected. A program argument named `--config` after commands such as `docker run IMAGE ...` remains untouched. Set `DOCKER_CONFIG` before invocation and use an interactive login or `--password-stdin` instead.

## Automatic run acquisition

`palimpsest run IMAGE` is local-first: cloud CAS/tags, successful BuildKit OCI exports, native OCI package receipts and retained acquired archives precede local Docker inspection and remote acquisition. Local build/package bindings take precedence over the retained mutable-reference cache. Every eligible OCI-profile-expanded Docker name is inspected before export; identical image IDs collapse to one source, conflicting IDs require an explicit reference. A broken configured Docker daemon is a hard failure, not permission to pull remotely.

```sh
palimpsest run alpine:3.20 --name alpine
palimpsest run api:v1 --registry corp --name api
```

Explicit authorities and `--registry` restrict named resolution to the selected authority/profile; local paths and digests remain local. Otherwise remote lookup tries `PALIMPSEST_REGISTRY` or the default first, then remaining OCI aliases in sorted order. Only protocol-level image absence permits fallback. Authentication, TLS, transport and source-verification failures stop. Native profiles are never queried as Docker `/v2`: use native `pull` first to retain a verified local OCI package receipt. Skopeo and the Linux amd64 KVM runtime prerequisites are required; unsupported hosts fail before acquisition.

Automatic pulls resolve Docker credentials for the selected host from per-registry `credHelpers`, then global `credsStore`, then inline `auths`. Docker Hub helpers receive `https://index.docker.io/v1/`. Helpers run in the caller's normal HOME/XDG and tool configuration, with the selected `DOCKER_CONFIG` and without Palimpsest API tokens/package keys. Only the selected host's credentials are written to a private temporary auth file for isolated Skopeo execution; staging is removed after success or failure. No native API/project helper key is reused for Docker authentication. Profiles retain their custom CA and explicit plain-HTTP setting; TLS validation remains enabled otherwise.

Acquired OCI archives are graph-verified through SourceCAS and retained with archive/root/manifest identities in owner-only local source storage. A requested `@sha256` index pin is not replaced by its amd64 child: digest-pinned copies preserve the complete index with `--multi-arch=all`, then select and verify the Linux amd64 image. This can download other platforms too, under the existing archive-size bound. Tag-based acquisition copies the selected platform only. Retained references permit later local reuse, not a guarantee that a mutable registry tag has been refreshed.

## Building and publishing

OCI builds keep the existing profile selection (explicit alias, then `PALIMPSEST_REGISTRY`, then default) for profile caches. They canonicalize output tags against that profile only when `--push` or `--registry` is given. Native builds always canonicalize their tags. For OCI profiles, repeated `-t/--tag` values and `build --push` publish via Buildx `type=registry`, and `--load` keeps Docker-format loading. `--runtime-push` is a separate legacy Hub SquashFS upload that uses the original `PALIMPSEST_TOKEN`, for either output protocol.

```bash
palimpsest build . \
  --frontend dockerfile \
  -f Dockerfile \
  --registry corp \
  --cache-registry hub \
  --cache-package project-apps/api \
  -t api:v1 \
  -t api:stable \
  --pull \
  --runtime-base sha256:<boot-image-digest> \
  --runtime-tag api-runtime-v1 \
  --push \
  --runtime-push
```

For OCI output only, `--load` loads a Docker-format result into the Docker store. Repeated external cache definitions use standard Buildx syntax:

```bash
palimpsest build . \
  --frontend dockerfile \
  -t registry.example.com/platform/api:v1 \
  --cache-registry hub --cache-package project-apps/api \
  --cache-from type=registry,ref=registry.example.com/cache/api \
  --cache-to type=registry,ref=registry.example.com/cache/api,mode=max \
  --push
```

Every online build in default `--cache-mode native` must authorize `cache:read` and `cache:write` on an exact native package before builder preflight or build-directory creation. Native output defaults to its selected profile and namespace/package; `--cache-registry NATIVE_ALIAS` and `--cache-package NAMESPACE/PACKAGE` can select the cache explicitly. Online OCI output in this mode **requires both flags**, even if `PALIMPSEST_TOKEN` is set. Cache packages have no tag/digest selector. No unqualified legacy-token cache writes remain; `HubClient.push_blob` refuses BuildKit-cache kind/media type. External cache imports/exports are OCI-only additive accelerators. `--cache-mode local` requires OCI output, uses managed host cache with no Hub access, and rejects native/external cache authorities. `--no-cache` is allowed in local cache mode or strict offline mode.

## BuildKit mirrors and private CAs

For OCI profiles, mirror, CA, plain-HTTP and TLS-skip settings belong to the BuildKit daemon, not client-side Docker commands. Native profiles are omitted from this generated config; their CAs instead verify native HTTPS directly:

```bash
palimpsest registry buildkit-config --output ./buildkitd.toml

docker buildx create \
  --name palimpsest \
  --driver docker-container \
  --buildkitd-config ./buildkitd.toml
docker buildx inspect --builder palimpsest --bootstrap

BUILDX_BUILDER=palimpsest palimpsest build . \
  --frontend dockerfile -t api:v1 --registry corp \
  --cache-registry hub --cache-package project-apps/api
```

Generating the file does not modify or restart an existing builder. The mirror/CA settings take effect only after the generated file is applied to an explicitly created or otherwise configured BuildKit builder. They do not change Docker Engine/Desktop's pull/push trust store, insecure-registry list, or mirror settings; those daemon settings remain independently managed.

## Immutable inputs and strict offline mode

Online Dockerfiles must use immutable remote inputs:

```dockerfile
# syntax=docker/dockerfile:1@sha256:<frontend-manifest-digest>
FROM registry.example.com/platform/base@sha256:<manifest-digest>
```

Mutable remote `FROM` tags, ARG-expanded remote image sources, unpinned external stages, and unchecked remote `ADD` inputs are rejected. This prevents an unchanged Palimpsest cache key from reusing work after a registry tag moves. A registry profile cannot relax this rule.

Strict `--offline` mode never loads `registries.toml` or resolves registry profiles. It never invokes registry authentication and never constructs a Hub or remote-registry client, so an offline build writes no typed native package reference. To publish its archive later, use native `push --input ARCHIVE --manifest sha256:...`. Docker may still read its selected `DOCKER_CONFIG` to locate the existing local builder; this is not filesystem-level isolation from Docker configuration. Network isolation and source validation prevent registry access during the solve. Offline mode rejects:

- `--registry`, `--cache-registry`, `--cache-package`, `--pull`, `--push` and `--runtime-push`;
- external `--cache-from` and `--cache-to` definitions;
- network-enabled build steps and remote/dynamic Dockerfile inputs.

Supply each Dockerfile base through a verified, digest-pinned local OCI layout with `--local-image`, use an already-bootstrapped local BuildKit builder whose network mode is `none`, and keep the runtime base in the local content store. See [BuildKit Cache and Block Runtime Workflow](buildkit-block-workflow.md#strict-offline-build) for the complete isolation contract.
