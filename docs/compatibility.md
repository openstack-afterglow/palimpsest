# Palimpsest Local Compatibility & Integration Contract

`palimpsest-local` provides an independently versioned Python library and CLI (`palimpsest`) that integrates with standalone Palimpsest Hub while enforcing strict artifact verification and local KVM runtime invariants. Afterglow is a separate authenticated BFF consumer. The current architecture map is [the root `ARCHITECTURE.md`](../ARCHITECTURE.md).

Palimpsest Hub's native `/v1` artifact API and external Docker/OCI `/v2` registries are distinct protocols and storage domains. The client does not reinterpret one as the other.

## Tracked ownership and evidence boundary

The [tracking manifest](../tracking/afterglow-palimpsest.json) follows Afterglow
`main`, with reviewed extraction baseline
`2862565c1f59eac0ef0904b97c905b177f12b335`. It does not pin a deployment or
redirect the scheduled workflow to a feature branch.

| Contract | Authority | Afterglow boundary |
| --- | --- | --- |
| Hub HTTP `/v1` | `hub/src/palimpsest_hub/main.py` and `api/hub.py`; `HubClient` is the native consumer | `backend/app/api/palimpsest/hub.py` and `services/service_proxy.py` authenticate the caller and forward token/project scope and `Upload-Offset`; not an embedded artifact API |
| Hub metadata and digest | Hub models/digest services, client canonical digest/reference verification | Separate Afterglow LayerArtifact/admin lineage and digest helpers remain; Hub layer/upload/export models must not return to Afterglow |
| OCI bundle export/import | Hub bundle service and client verified layout importer | BFF forwarding only; removed `palimpsest_hub_bundle.py` must not return |
| Local build/runtime and Union | Existing local client/runtime and Afterglow admin-only Union/Manila paths | Ownership unchanged by extraction tracking |

Reviewed boundary markers replace incidental implementation-file hashes for
the extracted facade and evolving client/runtime counterparts. Hash tracking
of the separate upstream digest/lineage helpers remains. Marker checks detect
missing files, removed required boundaries and reintroduced embedded ownership;
they are **structural**, not executable authentication or transfer proof.
The fixture regressions are synthetic marker inputs, not a simulated Hub.

The upload status route and exact `Upload-Offset` resume/finalize behavior,
project/creating-user visibility, received-byte digests, complete parent chains,
and the local importer's stricter media-type/member/descriptor validation
remain mandatory behavioral contracts. No runtime, protocol, storage or auth
implementation is changed here, and no fresh test, CI, Keystone, native KVM or
deployment result is claimed. See the [local checklist](testing.md).

---

## 1. Standalone Palimpsest Hub API Contract

`palimpsest-local` communicates with dedicated Palimpsest Hub instances over a native `/v1` REST API using project-scoped Keystone token authentication.

- **API Base Prefix:** `/v1`
- **Authentication Headers:**
  - `X-Auth-Token` (required project-scoped Keystone authentication token)
  - `X-Project-Id: <project_id>` (optional project ID scope header)
- **OpenAPI Security Scheme:** `KeystoneToken` (`apiKey` in header `X-Auth-Token`)
- **Content Media Types:**
  - `application/vnd.afterglow.palimpsest.layer.squashfs.v1` (SquashFS layer)
  - `application/vnd.afterglow.palimpsest.layer.config.v1+json` (Layer configuration metadata)
  - `application/vnd.afterglow.palimpsest.buildkit.cache.v1.tar` (portable BuildKit local-cache archive)
  - `application/vnd.afterglow.palimpsest.image.qcow2.v1` (Bootable qcow2 cloud image)
  - `application/vnd.afterglow.palimpsest.image.raw.v1` (Bootable raw cloud image)

### Local Client Endpoint Contract

The table below describes the native `/v1` endpoint surface supported by the standalone Palimpsest Hub API and `HubClient`.

| Method | Route | Description |
|---|---|---|
| `GET` | `/` | Root version discovery (OpenStack style) |
| `GET` | `/v1/` | Version discovery document |
| `GET` | `/v1/health` | Cheap process liveness (legacy `/health` alias retained) |
| `GET` | `/v1/ready` | Bounded SQL, Redis and local blob-store access checks |
| `GET` | `/v1/images` | Query boot images (`ubuntu_base`, `arch`, `os_variant`, `disk_format`, `limit`) |
| `GET` | `/v1/layers` | Query layers (`name`, `kind`, `chain_id`, `parent_digest`, `limit`) |
| `GET` | `/v1/layers/{digest}` | Retrieve layer metadata record |
| `GET` | `/v1/layers/{digest}/ancestors` | Retrieve ordered parent chain digests |
| `GET` | `/v1/layers/{digest}/blob` | Download image or layer blob (supports HTTP `Range`) |
| `POST` | `/v1/uploads` | Initiate resumable upload session |
| `GET` | `/v1/uploads/{session_id}` | Query authoritative upload offset & session status |
| `PATCH` | `/v1/uploads/{session_id}` | Append payload chunk (requires matching `Upload-Offset`; 409 on mismatch) |
| `PUT` | `/v1/uploads/{session_id}` | Complete upload session with layer metadata (requires matching `Upload-Offset`) |
| `DELETE` | `/v1/uploads/{session_id}` | Cancel active upload session |
| `POST` | `/v1/bundles` | Generate bundle tarball for stack (`refs`, `include_base_image`) |
| `POST` | `/v1/bundles/import` | Import OCI image-layout bundle with content-addressed digest re-verification |
| `POST` | `/v1/instances` | Retain immutable original request and allocate one exact-project image-backed Cinder root only; never Nova |
| `GET` | `/v1/instances`, `/v1/instances/{id}` | Observe retained/provider state only; never provider POST/DELETE |
| `POST` | `/v1/instances/{id}/advance` | Explicit exact-request/boot-volume advancement: `create-server` or pending `delete-volume` |
| `POST` | `/v1/instances/{id}/stop` | Original-writer exact-owned server stop |
| `DELETE` | `/v1/instances/{id}` | Exact-owned lifecycle deletion intent; prepared-volume-only cleanup dispatches separately through advance |

The prepared-root advance body requires `operation` (`create-server` or
`delete-volume`), original `request_id` UUID and exact bound `boot_volume_id`
UUID; additional fields are rejected422. Identity/phase conflicts return409,
foreign resources404 and missing original-subject writer authority403. Creation
advance requires current payload permission and the unchanged acceptance expiry;
cleanup does not extend or depend on creation lifetime. Both operations retain
durable non-replayed effect intents. Clients must journal each advancement before
its one HTTP attempt and use GET-only settlement after an unknown reply.

Instance projection retains existing fields and adds `provider_phase` with
`volume_preparing`, `volume_ready`, `server_attempted`, `delete_volume_pending`,
`delete_volume_ready`, `deleted`, `uncertain` or `legacy`, plus nullable
`server_create_attempted`. Only recognized private version1 with literal
no-attempt evidence emits false; legacy/malformed/missing history emits null,
never implied absence. Detail GET includes `Cache-Control: no-store` because SQL
observation can settle retained state, but GET cannot start/stop/delete provider
resources. A pending image download stays publicly `booting`; actual Nova is
requested only by explicit ready-volume advance. Prepared-volume-only DELETE
returns202 without Cinder DELETE even if already available. After
`delete_volume_ready`, explicit deletion advance performs at most one ordinary
unattached exact-owned volume DELETE; unknown replies remain unresolved until
actual Cinder404. Existing server-backed DELETE can still issue Nova DELETE.
No old client GET-poll loop implicitly starts a server, and no new instance
allocation is resumed for legacy server-backed records.

### Liveness and readiness

`GET /v1/health` and the legacy `GET /health` remain unauthenticated process
liveness checks returning HTTP 200 with `{"status":"ok"}`. They do not acquire
SQL sessions, contact Redis/Keystone, or touch the blob store.

`GET /v1/ready` is also unauthenticated. It returns HTTP 200 only when all three
dependency probes succeed, otherwise HTTP 503. Both responses use
`Cache-Control: no-store` and the same shape:

```json
{"status":"ready","checks":{"database":"ok","redis":"ok","blob_store":"ok"}}
```

On failure `status` is `not_ready`; each check is `ok`, `error`, or `timeout`.
Errors expose neither exception details nor credentials, URLs, SQL or paths.
The probes use the API's existing dependencies:

- **database:** acquire a session from the initialized API session factory,
  execute `SELECT 1`, verify its result, and close the session. An uninitialized
  factory fails; engine configuration alone is not success.
- **redis:** issue `PING` through the API's Redis client, including when that
  client was previously initialized. Redis is required here because export
  download tickets depend on it, even though many other routes do not.
- **blob_store:** resolve the configured store using the normal store factory;
  open the existing root as a directory and check effective-user read/write/
  search access. Check existing blob, upload, export and lock directories too.
  Missing child directories are allowed because the store creates them lazily;
  a missing root, non-directory path or denied access fails. The probe never
  creates directories or files, repairs permissions, or changes blob data.

All probes run concurrently under **one fixed two-second response wait budget**,
not two seconds per dependency. This budget includes waiting for SQL checkout,
driver cleanup and filesystem thread scheduling. A probe unfinished at the
deadline reports `timeout`; the response does not wait for cancellation or a
blocked filesystem syscall. At most one unfinished probe per dependency is
retained in each API process and shared by overlapping/subsequent requests.
Timed-out work continues until it finishes, preventing repeated checks from
queuing unbounded threads/connections. Finished results are not cached: a later
request starts a fresh probe. Client cancellation does not cancel shared probes;
application shutdown cancels/drains their async tasks before closing clients.

This is a point-in-time dependency-access signal, **not end-to-end readiness**.
It does not validate database schema/migrations or transaction writes, disk space,
actual file writes/fsync/durability, blob integrity, mount identity or cross-node
coherence. Permission checks cannot guarantee a later write will succeed.
It performs no Keystone authentication, token minting, Trust creation, Glance
request, or worker/KVM/build test. Authentication/authorization and worker health
remain separate operator checks. The deadline bounds the async response wait,
not kernel I/O or driver lifetime, shutdown time, or event-loop starvation; a
stuck probe remains a timeout on later requests until it finishes or the process
is restarted.

---

## 2. Docker/OCI Registry Compatibility

Palimpsest delegates the following commands to the installed Docker CLI while adding registry-profile reference resolution:

| Palimpsest command | Docker operation | Scope |
|---|---|---|
| `login`, `logout` | `docker login`, `docker logout` | Selected profile endpoint or explicit server |
| `pull`, `push` | `docker pull`, `docker push` | Ordinary Docker/OCI images |
| `tag` | `docker tag` | Local source image to resolved target reference |
| `images` | `docker images` | Local Docker image store |
| `image inspect` | `docker image inspect` | Local Docker/OCI image metadata |
| `image history`, `history` | `docker image history` | Image layer history; top-level alias retained |
| `image rm`, `rmi` | `docker image rm` | Local image removal; top-level alias retained |
| `image save`, `save` | `docker image save` | Docker image archive export |
| `image load`, `load` | `docker image load` | Docker image archive import |
| `docker ...` | Arbitrary Docker CLI arguments | Generic passthrough without profile reference rewriting |

These top-level image commands are intentionally separate from Hub boot-image commands such as `palimpsest image ls`, `image pull`, and `image push`. Registry operations use Docker's existing `DOCKER_CONFIG` or `~/.docker` credential helpers; the Palimpsest profile file contains no credentials and accepts login passwords only through Docker's interactive flow or `--password-stdin`. The generic passthrough rejects a Docker-global `--config` override before the subcommand and all `login -p|--password` forms, runs without a shell, and returns Docker's exit status.

Registry profiles live at `${XDG_CONFIG_HOME:-~/.config}/palimpsest/registries.toml`. For an unqualified reference, an explicit registry in the reference wins, followed by `--registry`, `PALIMPSEST_REGISTRY`, and the configured default. The immutable built-in `docker` profile resolves through `docker.io` and adds `library` to one-component repository names.

Profile mirrors, CA files, plain-HTTP, and TLS-skip settings are inputs to `palimpsest registry buildkit-config`; they are not applied automatically to Docker Engine or an existing BuildKit daemon. The generated `buildkitd.toml` must be supplied to an explicitly configured builder. It does not alter Docker Engine/Desktop's pull/push trust store, insecure-registry list, or daemon mirrors. See [Docker/OCI Registry Profiles](registries.md).

---

## 3. Resumable Transfer Protocols

### Resumable Range Downloads (`pull_blob`)
- Downloads write to `<destination>.part` accompanied by an owner-only JSON sidecar tracking target digest, URL, and expected size.
- If interrupted, subsequent pull attempts issue `Range: bytes=<part_size>-`.
- Upon receiving `HTTP 206 Partial Content`, bytes are appended to `<destination>.part`.
- If the server answers `HTTP 200 OK`, the client truncates the partial file and restarts the transfer from byte zero.
- Complete downloads are verified against the declared SHA-256 digest before atomic promotion into `<state>/store/blobs/sha256/<hex>`.

### Crash-Safe Resumable Uploads (`push_blob`)
- When pushing a blob, `HubClient` checks Hub upload short-circuit APIs (`already_present` or `registered`). Existing verified blobs bypass payload transfer only when the returned canonical descriptor is compatible; a conflicting name/kind/media/chain/base/architecture fails explicitly.
- For active uploads, transfer progress is recorded in `<state>/transfers/<digest_hex>.json` storing `{session_id, declared_digest, acknowledged_offset, path_fingerprint}`.
- If interrupted, the client queries `GET /v1/uploads/{session_id}` to retrieve server-acknowledged `received_bytes`, seeks to that exact offset, and resumes streaming via `PATCH` with `Upload-Offset: <offset>`.
- Session status, append, finalize and abort require the exact original project and creating user. Another user in the same project cannot resume the session; historical sessions lacking a creating user fail closed. Legacy project comparisons remain byte-exact even when the database uses a case-insensitive collation.
- **Hub Fallback:** If the remote Hub returns `HTTP 404` or `HTTP 405` for the upload offset query (indicating an older Hub without offset resumption), `palimpsest-local` deletes the local checkpoint and creates a fresh upload session. It never blindly replays chunks against an unverified offset.

---

## 4. Storage & Runtime Invariants

### Immutable Base Disks & Qcow2 Overlays
```text
[ Immutable Base Image: blobs/sha256/<hex> ]  <──  qemu-img backing link
                       ▲
                       │
[ Per-Run Writable Overlay: overlay.qcow2 ]  ──> Attached as RW vda
```
- Content-addressed base images (`qcow2`/`raw`) are stored read-only (`0444`).
- Base images are **never attached read-write** to any domain.
- All `run` and `build` invocations create a new qcow2 overlay (`overlay.qcow2`) as the sole writable disk (`vda`). This preserves base image digests and prevents state corruption.

### Virtio Disk & Layer Limits
- SquashFS layers are attached as read-only virtio-blk disks (`vdb`..`vdz`).
- Project named storage is attached as a writable raw ext4 block disk; NFS and host binds are not used.
- **Maximum Additional-Disk Limit:** SquashFS layers plus writable project volumes may total at most 25 disks (`MAX_LAYER_DISKS = 25`).
- Serial numbers are derived from the first 20 hex characters of the layer's SHA-256 digest (`virtio-<serial>`).

### Storage Relocation & Lima Disk Invariants
- `palimpsest store move` relocates the Palimpsest state root (`store`, `runs`, `projects`, `builds`, `tags`, etc.) after enforcing that no runs or projects are active.
- **Lima-Managed Disk Notice:** `limactl disk` persistent volumes live under Lima's own storage directory (`~/.lima`) and are **not** moved by `palimpsest store move`.

---

## 5. Unsupported Base-SquashFS Policy

> **Policy Directive:** Official Ubuntu `base.squashfs` rootfs artifacts MUST NOT be used as a boot or lower runtime layer.

- Official Ubuntu cloud-image `base.squashfs` is a rootfs archive, not a boot disk. It lacks `linux-image-*` and `linux-modules-*` kernel packages.
- Placing `base.squashfs` under `/usr` conceals kernel module paths at `/usr/lib/modules/$(uname -r)` and introduces performance penalties from SquashFS compression over root filesystems.
- **Enforced Rule:** VM stacks must boot from a verified bootable `qcow2` or `raw` cloud image base disk. SquashFS layers are reserved exclusively for application deltas, toolchains, and package layers mounted under `/opt/layers/merged`.

---

## 6. Scope & Runtime Limitations

| Feature / Scenario | Supported in v1 | Details / Workaround |
|---|---|---|
| Host Platform: Linux x86_64 | Supported (libvirt/KVM) | KVM acceleration, `q35` machine, `/dev/kvm`, `qemu:///system`, libvirt default network. |
| Host Platform: Linux aarch64 | Supported (libvirt/KVM) | KVM acceleration, `virt` machine + EFI firmware, `/dev/kvm`, `qemu:///system`, libvirt default network. |
| Host Platform: macOS arm64 (Default) | Supported (Lima/VZ) | Apple Silicon default runtime. Uses Lima/VZ backend with persistent `limactl disk` volumes and static TCP port forwarding. |
| Host Platform: macOS arm64 (Experimental) | Supported (`libvirt-hvf`) | Explicit `--backend libvirt-hvf` for conventional aarch64 cloud images only: Hypervisor.framework via `qemu:///session`, `virt`/GICv3/UEFI, `hdiutil` seed ISO and SLIRP loopback SSH `hostfwd` on a virtio-mmio NIC (no libvirt network driver or competing PCI slot). Owned EFI NVRAM is removed with the owned run tree. The default remains Lima/VZ; OCI-root is Linux KVM only. |
| Root Overlay / Pivot (conventional cloud-image path) | **Unsupported** | The conventional runtime keeps the merged tree at `/opt/layers/merged` and does not modify `/` or `/usr`. The separate Linux-amd64 OCI-root path has its own root-transition contract; see [the public runtime roadmap](oci-public-runtime-roadmap.md) and [root proof](oci-root-proof.md). |
| Remote KVM (`qemu+ssh://`) | **Unsupported** | Local `qemu:///system` daemon connection only. |
| Multi-Host Scheduling | **Unsupported** | Single-host local KVM execution only. |
| `palimpsest.yml` projects | **Supported strict subset** | Multi-VM services, dependency-started ordering, environment, typed cloud-init, one network, persistent named block volumes, and lifecycle commands. Unknown Compose fields fail closed. |
| Project storage | **Block only** | KVM raw ext4 `virtio-blk` or Lima standalone disks; one writable attachment per volume. No NFS, bind mount, or shared-writer filesystem. |
| Project port publishing | **Lima TCP only** | Lima uses static `portForwards`. Current KVM/libvirt network interfaces reject `ports`; hidden iptables/nftables DNAT is never installed. |
| Project networking | **One default/external network** | Managed custom networks, multi-NIC, aliases, and service DNS are not implemented. |
| Project cloud-init | **Typed subset** | `packages`, `write_files`, and argv-form `runcmd`; raw MIME/user-data and runtime-owned paths are rejected. |
| OCI `/v2` Registry API | **Supported through external registries** | Docker-compatible commands and Buildx outputs use the installed Docker CLI. Palimpsest Hub itself remains `/v1` only and is not an OCI registry server. |
| Native registry implementation | **Native `/v1` packages only** | Project-scoped `namespace/package:tag` publication/pull uses Palimpsest Hub `/v1` with package keys ([contract](project-package-registry.md)). There is no `/v2` server; genuine OCI registry commands still depend on Docker. |
| Mutable remote Dockerfile inputs | **Unsupported** | Remote `FROM`, frontend, and external-stage identities must be fully qualified and digest-pinned; profiles do not rewrite Dockerfiles. |

The project schema, lifecycle state, interpolation rules, and backend-specific limitations are specified in [Declarative multi-VM projects](projects.md).

---

## 7. BuildKit Cache and Single-Block Runtime Contract

The Dockerfile/BuildKit interface is experimental and does not replace the v1 `Palimpsestfile` contract until its Linux KVM acceptance gates pass.

- BuildKit cache keys describe reusable solve results. They are not SquashFS blob digests.
- Online builds in default native cache mode consult the Hub cache index before executing a miss. Returned content is SHA-256 verified before BuildKit import; Hub errors fail closed rather than falling back to an implicit rebuild. Repeated command/profile `cache-from` and `cache-to` backends are additive and cannot replace mandatory Hub participation in that mode. `--cache-mode local` requires OCI output and uses managed host cache without Hub access; it rejects native/external cache authorities and is not itself an offline guarantee.
- `build --push` publishes the OCI output through Buildx. `build --runtime-push` uploads the verified SquashFS runtime block through Hub `/v1`; the flags are not aliases.
- Strict `--offline` builds accept only local contexts, digest-pinned local OCI images, a local runtime base, and local cache. They require an already-bootstrapped local `docker-container` builder whose container network mode is `none`, enforce `--network none` for build steps, do not load Palimpsest registry profiles or invoke registry authentication, and create no Hub or remote-registry client. Docker may still read its selected `DOCKER_CONFIG` to locate that local context and builder. `--registry`, `--pull`, both push flags, and external cache backends are rejected.
- Dockerfile/OCI layers are compacted into one deterministic SquashFS runtime block for the conventional Dockerfile/BuildKit runtime path, so VM disk and mount counts do not grow with Dockerfile instruction count. This single-block statement does not describe the separate OCI-root layer-occurrence materializer.
- Linux KVM already attaches SquashFS artifacts as read-only raw `virtio-blk` disks. There is no active NFS layer-attachment implementation in this repository.
- Lima/VZ copies layer files into the guest and mounts them with `loop,ro`. It is a functional Apple Silicon path, not evidence for Linux KVM block transport or production startup performance.
- Runtime artifact metadata records the BuildKit platform and normalized cloud-image architecture, not a host-specific bus. The per-run state records the actual KVM `virtio-blk` or Lima SCP/loop attachment path.
- The conventional runtime block remains mounted below `/opt/layers/merged`; root pivot and complete OCI rootfs semantics remain unsupported there. OCI-root's distinct actual-`/` implementation and constraints are documented in [the public runtime roadmap](oci-public-runtime-roadmap.md).

The complete interface, performance matrix, receipt fields, and acceptance gates are specified in [BuildKit Cache and Block Runtime Workflow](buildkit-block-workflow.md).

---

## 8. Parent Changes and Verification Stages

A layer names its parent and its base image by digest, and a tag cannot move to different bytes. A new version of a parent therefore changes nothing that exists: children, runs and Hub instances stay bound to the digests they recorded. A lineage on a new parent exists only after each child is built again on it. Palimpsest does not rebuild descendants automatically.

`palimpsest layer impact REFERENCE [--replacement REFERENCE]` shows, from recorded local metadata and without changing anything, which stored layers descend from a layer or base image, which local runs, projects and retained instances stay bound to them, and what a new lineage would need. Rebuild, reconversion, transfer and deployment are reported as separate states because they are separate actions with separate caches:

- A `Palimpsestfile` layer needs its recipe run again as a whole, and the recipe must first be edited to name the new parent: it names `FROM` and `LAYER` by digest, and only the recipe's digest is recorded.
- A committed or imported layer has no recorded recipe.
- A BuildKit runtime pack bound to a changed base image needs a new pack, not a new build: the base image is not an input of the Dockerfile build, BuildKit decides step reuse from the real inputs of each step, and the pack cache has its own key, which binds the base image.
- The OCI-to-SquashFS conversion cache of pulled images re-converts only the layers after a changed parent.

Descendants that exist only on a Hub or on another host are not listed. A stored layer that names the changed artifact but cannot be reached because a layer between them is not stored is listed as `unreached`.

Compatibility is reported per stage, and a stage that nothing evaluated is `unverified`, not safe:

| Stage | What it covers | Evidence in the product today |
|---|---|---|
| `structure` | parent chain, digests, artifact kinds, base binding, declared architecture | recorded metadata (`layer impact`): `failed` for another kind or architecture or a replacement that descends from the replaced layer; `unverified` when a base or chain cannot be compared |
| `filesystem` | path collisions, overwrites, whiteouts and opaque directories | Local `layer impact` has no stored listing. Hub base migrations compare kept layers to bases; Hub compositions compare the selected layers to one another using verified stored listings. |
| `distribution_abi` | distribution release, libc and library ABI, package dependencies | none; always `unverified` |
| `kernel_device` | guest kernel, drivers, devices, GPU | none; always `unverified` |
| `smoke_test` | an actual run of the combination | none recorded; always `unverified` |

There is no overall "compatible" result. A passed stage does not establish the stages after it. Layers are ordered changesets: a later layer may overwrite or delete paths of an earlier one, so overlapping paths are reported by the filesystem stage as findings to acknowledge, not forbidden. Existing VMs and writable data are never updated or migrated by any of this.

Managed composition requires a recorded shared amd64 Ubuntu base and complete selected layer ancestry. It refuses incompatible declarations, ancestor-after-descendant order, protected identity restoration, and unverified listings. Filesystem findings do not grant any authority, and package-state acknowledgement accepts overwrite or deletion, not a package database merge. The publication and operator-native start or resume each require their own explicit decision. [Composition workflow](cli/workflows.md#compose-a-published-oci-root-with-selected-layers)

---

## KVM Release Gate Notice

> **Mandatory Release Gate:** Package release `v0.1.0` and Afterglow dependency cutover remain blocked until the required physical Linux x86_64 KVM integration contract is successfully and independently executed (`pytest -m kvm`). This document defines the boundary; it does not claim that a test or live proof was run during this documentation change.
