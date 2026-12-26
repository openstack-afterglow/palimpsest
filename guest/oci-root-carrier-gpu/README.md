# oci-root GPU carrier inputs

A second variant of the Hub `oci-root` carrier (see [`../oci-root-carrier/README.md`](../oci-root-carrier/README.md))
for instances that are given NVIDIA GPUs by PCI passthrough. It has its own inputs, its own output
and one more guest file; the CPU carrier's inputs and bytes do not depend on anything here.

**No GPU computation has been run with this carrier.** It was built reproducibly and booted in local
QEMU TCG, which has no NVIDIA device. What that shows and what it does not is listed at the end.

## What is pinned

- `packages.json`: the request. `driver` names a second `snapshot.ubuntu.com` timestamp, the driver
  version, the module directory, the kernel packages and the driver packages.
- `inputs.lock.json` (schema `palimpsest.instance.oci-root.gpu-carrier-lock.v1`): every `.deb` with
  URL, size and SHA-256. The build reads only this file.

| | |
|---|---|
| Kernel | `6.8.0-134-generic` (`linux-image`, `linux-modules` 6.8.0-134.134) |
| Driver | NVIDIA `535.309.01`, proprietary kernel module (Pascal cards need it, not the open one) |
| Kernel modules | `linux-objects-nvidia-535-6.8.0-134-generic` and `linux-signatures-nvidia-6.8.0-134-generic` 6.8.0-134.134: Canonical's prebuilt objects and detached signatures for exactly this kernel ABI |
| User space | `libnvidia-compute-535` and `nvidia-utils-535` `535.309.01-0ubuntu0.24.04.1` |
| Snapshot of all of the above | `20260708T000000Z` (`driver_snapshot`), component `main` and `restricted` |
| Everything else | the CPU carrier's snapshot `20261220T000000Z` and builder image |

The CPU carrier's kernel is `6.8.0-147-generic`. This variant does not use it because Ubuntu built no
535 modules for it: at `20261220T000000Z` the archive has `linux-objects-nvidia-535-*` for the ABIs
134 and 136 only, and its `libnvidia-compute-535`/`nvidia-utils-535` are 13 kB transitional packages
that depend on the 580 branch. At `20260708T000000Z` the kernel, the module objects and the real
user-space packages of one driver version are offered together, so the pair comes from there.

```sh
hub/.venv/bin/python scripts/build_oci_root_carrier.py --variant gpu resolve   # network; rewrites the lock
hub/.venv/bin/python scripts/build_oci_root_carrier.py --variant gpu build --output <new dir> --check-reproducible
nice -n 10 hub/.venv/bin/python scripts/run_oci_root_carrier_tcg.py --carrier <that dir> --evidence <new dir>
```

## What the build makes

`disk.raw` with three partitions: `PAL-BOOT` (kernel, initramfs, manifest), a read-only driver
partition (MBR type `da`, a SquashFS image padded to a whole MiB) and `PAL-STATE`, which stays the
last one because the guest grows it. With the current pins the disk is 342884352 bytes (327 MiB):
the CPU carrier's 225 MiB and a 102 MiB driver partition.

The driver partition holds

- `lib/modules/6.8.0-134-generic/kernel/nvidia-535/{nvidia,nvidia-uvm}.ko` with `depmod` indexes of
  their own. The build runs the package's own `BUILD` script, which links the shipped objects,
  compares each module with the package's `SHA256SUMS` and appends the signature; nothing is
  compiled. It then requires the lock's driver version, the kernel's `vermagic`, a signature, and
  that `depmod -e` finds no imported symbol the pinned kernel lacks.
- `usr/local/nvidia/lib`: `libcuda`, `libcudadebugger`, `libnvidia-ml`, `libnvidia-nvvm`,
  `libnvidia-opencl`, `libnvidia-pkcs11`, `libnvidia-pkcs11-openssl3`, `libnvidia-ptxjitcompiler`
  and their links; `usr/local/nvidia/bin/nvidia-smi`; `lib64` is a link to `lib`. Any other file
  name in the packages' library directory stops the build, and so does a file that needs a library
  outside the C library family. No C library is in this directory.

Nothing of the driver is in the initramfs. It gets `etc/palimpsest/gpu.json` (driver version, kernel
release, partition number, size and SHA-256 of the SquashFS image), the fifth guest file
`hub_instance_gpu.py`, and the C library stubs that `nvidia-smi` needs when PID 1 runs it.

Next to the disk, `source.json` has, besides what a CPU build records, `variant`, `kernel_release`,
`disk_bytes`, `gpu` (digest and signer of each module, digest of each library, digests of the
kernel and driver archives) and `hub_carrier`: the keys the Hub's carrier record needs for this disk.

## What the guest does

Without `gpu` in the instance's spec: exactly the CPU carrier's boot. The driver partition is not
read and no module is loaded.

With `gpu: {driver_version, device_count}` (the Hub sends it for a GPU profile), on the first boot
and on every reboot, before the volume is grown or a layer is fetched:

1. the running kernel and the requested driver version must be the carrier's;
2. the driver partition must hash to the digest in the initramfs; it is mounted read-only at
   `/.palimpsest/gpu`;
3. `nvidia-smi -h` must run with the carrier's own loader and C library;
4. `nvidia` and `nvidia_uvm` are loaded from the partition;
5. the loaded driver's version must be the requested one, and both the NVIDIA display-class PCI
   functions and the devices the driver claimed must number exactly `device_count`;
6. `/dev/nvidiactl`, `/dev/nvidia<minor>`, `/dev/nvidia-uvm` and `/dev/nvidia-uvm-tools` are created
   with the majors the kernel lists and mode 0666;
7. `nvidia-smi --query-gpu=index,uuid,driver_version` must list that many distinct devices of that
   version. Persistence mode is requested; a refusal is ignored.

Then, in the composed root:

- `/usr/local/nvidia` is a read-only bind mount of the driver directory (`bin`, `lib`, `lib64`).
  The mount point is made in the upper layer; no image layer is changed. An image that keeps files
  at `/usr/local/nvidia` is refused.
- `/usr/local/bin/nvidia-smi` links to the tool unless the image has that name.
- `/etc/ld.so.conf.d/zz-palimpsest-nvidia.conf` names `/usr/local/nvidia/lib` and PID 1 runs the
  image's own `ldconfig` after the root switch. That is how an SSH session and a user other than
  the workload's find the libraries. An image without `ldconfig` (musl) has only the next item.
- The workload's `PATH` and `LD_LIBRARY_PATH` get `/usr/local/nvidia/bin` and `/usr/local/nvidia/lib`
  appended after the image's own entries. NVIDIA's CUDA images name these directories already.
- SSH inherits the image's login environment, not the workload's `PATH`. Use
  `/usr/local/nvidia/bin/nvidia-smi`, not a bare `nvidia-smi` or an image-owned link. The library
  cache note above still applies.

Console lines: `gpu-assets device=… verified=1`, `gpu-request count=… driver=… pci=…`,
`gpu-module name=… loaded=1`, `gpu ready=1 count=… driver=… kernel=… persistence=…`,
`gpu-root target=/usr/local/nvidia readonly=1 link=… configuration=…`, `gpu-libraries cache=…`.

Any failure ends the boot with `failed stage=gpu code=<code>` and, while the bootstrap capability
is held, an error result whose `stderr` names the code. Nothing runs without the GPU.

| Code | Meaning |
|---|---|
| `gpu_spec` | the request is not `{driver_version, device_count}` |
| `gpu_kernel_mismatch`, `gpu_assets_manifest` | the carrier is not the disk it was built as |
| `gpu_driver_version_mismatch` | the profile names another driver than the carrier ships, or the loaded driver or `nvidia-smi` report another |
| `gpu_assets_missing`, `gpu_assets_digest_mismatch` | no driver partition, or other bytes than were built |
| `gpu_tool_unusable` | `nvidia-smi` does not start |
| `gpu_device_absent` | the module did not load and the PCI bus has no NVIDIA display function: the flavor passed nothing through |
| `gpu_module_load_failed` | a device is there and `nvidia` or `nvidia_uvm` did not load |
| `gpu_device_count_mismatch` | other than exactly `device_count` devices on the bus, claimed by the driver or listed by `nvidia-smi` |
| `gpu_device_major`, `gpu_device_identity` | the kernel's device numbers are unreadable, or a node exists with other numbers |
| `gpu_smi_failed`, `gpu_smi_output` | the query failed or its answer is not what was asked |
| `gpu_unsafe_mountpoint`, `gpu_mountpoint_occupied` | `/usr/local/nvidia` of the image is reached through a link, or holds files |

## Hub configuration

The operator uploads `disk.raw` to Glance (raw, bare) and adds its id to
`PALIMPSEST_HUB_INSTANCE_OCI_ROOT_CARRIERS` with the two keys of `source.json`'s `hub_carrier`:

```json
{
  "<Glance image id>": {
    "architecture": "x86_64",
    "os_type": "linux",
    "os_hash_algo": "sha512",
    "os_hash_value": "<os_hash_value Glance reports for the uploaded disk>",
    "contract": "palimpsest.instance.oci-root.carrier.v1",
    "gpu_driver_version": "535.309.01",
    "disk_bytes": "342884352"
  }
}
```

and binds a GPU profile to it in `PALIMPSEST_HUB_INSTANCE_GPU_PROFILES`: `image_id` is the carrier,
`driver_version` is the carrier's driver.

```json
{
  "<profile name>": {
    "image_id": "<the same Glance image id>",
    "flavor_id": "<flavor whose pci_passthrough:alias is exactly pci_alias>",
    "pci_alias": "<alias>:1",
    "driver_version": "535.309.01",
    "device_count": 1,
    "project_ids": ["<project id, 32 hex digits>"]
  }
}
```

`pci_alias_alternatives` (optional, also for `oci-chroot` profiles) lists reduced forms of `pci_alias` that
the flavor may declare instead, for example `["gpu:1"]` next to `"gpu:1,audio:1"`. Asking Nova for the
audio function lets it pair the GPU of one card with the audio of another, so that one VM blocks two
cards; with this key an operator can take the audio alias out of a flavor without a gap in service.
A profile without the key accepts only `pci_alias`, as before.

A request then names `runtime_mode: "oci-root"`, that `image_id`, that `flavor_id` and
`gpu_profile`. The Hub refuses every other combination before it reads quota: see ARCHITECTURE.md.
`boot_gib` must hold the layers, `writable_gib`, 256 MiB, 4 % of the volume, another 256 MiB and the
102 MiB driver partition; the refusal names the smallest sufficient value.

## Pin maintenance and reboot diagnosis

Review Ubuntu kernel/module and NVIDIA driver advisories before enabling this carrier, at least
monthly while it is offered, and promptly when a relevant advisory or end-of-support notice lands.
Do not update one pin in isolation: select a supported Ubuntu kernel ABI, signed modules and
matching NVIDIA user space as a set. Verify package provenance, signatures, published hashes and
reproducible carrier bytes. Requalify the ordinary boot and fail-closed paths in TCG, then real
Nova CPU-only boot, CUDA, SSH/non-root use and reboot on **both** supported cards. Promote only the
new digest with a matching carrier/profile after explicit authorization. If no patched compatible
set is available for an applicable security fix, withhold new launches instead of silently moving
one pin or falling back to CPU.

If a GPU disappears on a reboot after the first result was acknowledged, the guest does not run
the workload and reports the failure on the serial console only. The bootstrap channel is not a
long-lived health API; do not treat the previously acknowledged Hub result as reboot health.

## What local emulation showed, and what it did not

Shown in QEMU TCG with this disk: the ordinary boot cases of the CPU carrier's suite without a GPU
request; with a GPU request and no device, the partition is verified and mounted, `nvidia-smi -h`
runs, the pinned kernel accepts the signed `nvidia` module (no signature, version or symbol
complaint) and the driver says `NVRM: No NVIDIA GPU found`, and the boot fails closed with
`gpu_device_absent`; a profile for another driver fails with `gpu_driver_version_mismatch` before
anything is mounted; and, in an ordinary Ubuntu boot, root can mount the partition over SSH and the
image's own loader, `ldconfig` and another user can use its tool and libraries.

Not shown by TCG: `nvidia` and `nvidia_uvm` initialising a device, the device numbers of a loaded
driver, the `nvidia-smi` query, the read-only bind and `ldconfig` as PID 1 performs them, CUDA in a
workload, an SSH session or as another user, a reboot of a GPU instance, KVM and Nova passthrough
with this kernel. The GSP firmware (`nvidia-firmware-535-535.309.01`) is not on the disk; whether
the driver asks for it on an RTX 3060 was not checked (a GTX 1080 Ti has none). `nvidia-persistenced`,
`nvidia-modprobe`, OpenCL's ICD file, the display, encode and decode libraries and the
`nvidia_modeset`/`nvidia_drm` modules are not shipped.
