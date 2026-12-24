# Design: OCI-root instances next to oci-chroot

Status: CPU admission and carrier implemented and exercised in local QEMU TCG. No KVM, Nova, GPU, or performance qualification.
GPU (2026-12-23): a GPU carrier variant and its Hub admission are implemented and exercised offline and in local QEMU TCG, which has no NVIDIA device. No GPU computation has been run.

## Two tracks, one front door

| | `oci-chroot` (default) | `oci-root` (new) |
|---|---|---|
| Boot disk | Ubuntu cloud image | Palimpsest carrier image |
| PID 1 | systemd of the base OS | Palimpsest init |
| `/` seen by SSH | base OS | composed image |
| Workload | `chroot` under a systemd service | child of PID 1 in the real root |
| Layer source | Hub HTTPS capability | same |
| Writable space | 8 GiB ext4 file (default) on the boot disk | partition on the boot disk |
| Base OS packages, snap, cloud-init | present | absent |

Both modes share image jobs, published layers, quota, instance rows, readiness/restart/result reports and cleanup. The request differs in one field. Stored rows without the field mean `oci-chroot`.

`spec["mode"]` already carries provenance (`oci-chroot` / `application`) and several paths compare it exactly: GPU and cluster profiles, layer-stack admission, retained-instance reuse. The new selector is therefore a separate field, `runtime_mode`, so existing comparisons keep their meaning.

## Boot sequence

1. Nova boots the carrier volume. GRUB loads the pinned kernel and initramfs.
2. PID 1 mounts pseudo-filesystems and the state partition, brings up the NIC with DHCP, reads Nova metadata. DHCP and metadata failures that can pass (no lease, 503, refused) are retried with bounded backoff: on a first boot until the bootstrap expiry (600 s while it is unknown), on a reboot without a bound.
3. It validates the spec, downloads each layer from the Hub with the single-use capability and checks size and SHA-256. Bytes go to the boot volume.
4. It mounts SquashFS layers read-only and composes OverlayFS with the upper on the boot volume.
5. It moves the pseudo-filesystems and switches the actual root (`switch_actual_root` in `nova_ceph_boot.py` is the reviewed precedent).
6. It validates the workload identity, starts SSH and the workload, and checks liveness after the readiness probe before reporting. Assembly, pending result, and acknowledged result are separate durable states.
7. It stays as PID 1: signals the workload group before reaping its leader (`waitid(WNOWAIT)`), reaps other children, writes workload output to a bounded rotating log on the state partition (`/.palimpsest/state/log/workload.log`, 16 MiB plus one rotated file), applies the restart policy, handles ACPI shutdown. The console carries only the carrier's own diagnostics, never workload output. There is no option to send workload output to the console.

Failure before step 6 reports `error` through the existing result endpoint and prints a bounded reason on the console. It never falls back to `oci-chroot`.

## Decisions

**Carrier is generic.** The existing carrier embeds a per-run seed and must not be published. The new one contains no secrets, is built once per kernel version, pinned by digest in Hub configuration like today's qualified base images, and reused by every instance.

**PID 1 language.** Reuse the tested Python in the initramfs for the first phase, because the assembly, supervision and evidence code already exists. Measure its memory against the 15.4 MiB of `runner.py`. The freestanding C init in `guest/stage1` is a local KVM design with a no-NIC contract, so it is not a drop-in replacement.

**SSH.** The carrier supplies Ubuntu's dynamically linked Dropbear and `dropbearkey` under the reserved view. At build time their ELF interpreters and transitive RPATH are set to the carrier runtime, so that both direct exec and Dropbear's per-connection `fexecve` use it. No `LD_LIBRARY_PATH` or carrier system library is injected into the image environment. In the earlier build, the explicit loader command reached the listener only; the child used the image interpreter (Ubuntu: missing `libtomcrypt.so.1`; Alpine: interpreter absent, `fexecve` returned ENOENT and Dropbear used the fork fallback).
- Key: the Nova key pair only. No passwords.
  On reboot the private record binds the root home and identifies Nova keys by their public key,
  not the spelling of the line. User additions of other identities stay. The record is widened
  before replacement and shrunk only afterwards. A failed, oversized (>1 MiB), or incomplete
  read is not input to a rewrite. A bounded read must reach EOF at the file's reported size;
  with no revocation and a trusted record, the key file can be left unchanged. With an outstanding
  revocation SSH stays off unless removal is proved. A changed home or unreadable record also
  keeps SSH off.
- User: the image's root, because arbitrary images have no `ubuntu` account. An explicit image user can be allowed later.
- Shell: the image's own executable, listed root shell. Without a root account or suitable shell, SSH is disabled with a console reason; the workload can still run. No carrier-shell fallback.
- Host keys: generated at first boot, kept in instance state, printed on the console so clients can pin them.

**Internal files.** Tools and state live under one reserved directory. An image that already contains that path is rejected before any allocation, not silently hidden.

**DNS and identity.** PID 1 writes `/etc/resolv.conf`, `/etc/hosts` and `/etc/hostname` in the upper layer only. Each is a new file renamed over the name: a symbolic link there (from the image, or made later in the retained root, as systemd-resolved does) is replaced and never followed. A reboot that cannot write one of them warns on the console and continues. Hub lookups use DHCP DNS over UDP only: truncated replies are discarded and there is no TCP fallback. An invalid Hub TLS certificate is final on first boot, not a transient retry.

**Reboot.** Nova reboot must return to the same upper. The retained spec excludes the bootstrap capability. Layers are re-verified from disk. A pending first result is the exception: replay the same body using the metadata capability, without fetching the layers again or deciding a new result. The replay continues after the capability expired, because the Hub may hold the result while only its 204 was lost: for an `oci-root` row the Hub then acknowledges the identical body and nothing else. The guest stops the workload (`result_undelivered`) only when replays are refused repeatedly after the expiry: five refusals in a row, the first and the last at least 300 s apart, with any other outcome starting the count again. One refusal is not enough because the Hub's 404 carries no mark of its own and a proxy in front of it can answer the same. The alternative, a Hub-specific marker on the refusal, would be exact but changes the guest-facing contract and was not chosen.

## GPU

OCI images carry no kernel or driver. A GPU carrier variant ships a driver built for its kernel; PID 1 loads it and makes the matching user libraries visible in the composed root. Precedent: the external-SDK experiment of 2026-11-02 computed with CUDA on an RTX 2000 Ada after an initramfs root switch. That did not go through the public Hub API, and it was one GPU model.

Implemented on 2026-12-23, locally only (`guest/oci-root-carrier-gpu/README.md`). **Nothing has computed on a GPU with it.**

**A separate variant, not a bigger carrier.** The GPU carrier has its own lock and output; the CPU carrier's inputs, guest files and bytes stay what was qualified. The fifth guest file exists only in the GPU variant and extends the boot sequence from outside, so the four shared files are identical in both.

**Kernel and driver are one pinned pair.** NVIDIA 535.309.01 has computed on both an RTX 3060 and a GTX 1080 Ti in this cloud, and one branch must serve both; Pascal needs the proprietary module. Ubuntu's prebuilt, signed `nvidia-535` module objects exist for the kernel ABIs 6.8.0-134 and -136 only, not for the CPU carrier's 6.8.0-147, and the real 535 user-space packages are gone from the newer snapshot (transitional packages for 580). The GPU variant therefore takes kernel 6.8.0-134, its module objects and signatures and the 535.309.01 user space from one earlier snapshot, all pinned by SHA-256. Compiling the module in the builder (DKMS) was not chosen: it needs a compiler and kernel headers, is not Canonical's signed build and is harder to reproduce.

**Driver on the disk, not in memory.** Modules, libraries and `nvidia-smi` are about 290 MiB unpacked. They are one SquashFS image (107 MiB) on a read-only partition between `PAL-BOOT` and `PAL-STATE`; the initramfs holds only its digest. PID 1 verifies the digest on every boot before it mounts the partition.

**Verification before exposure, on every boot.** With `spec.gpu` PID 1 loads `nvidia` and `nvidia_uvm`, compares the loaded driver version and the exact device count (PCI functions, devices the driver claimed, devices `nvidia-smi` lists) with the profile, and creates the device nodes from the numbers the kernel reports. Any difference is one of sixteen fixed codes and ends the boot like any other failure. It never continues without the GPU.

**One fixed directory, read-only.** The driver's `bin` and `lib` are bound read-only at `/usr/local/nvidia`, the directory NVIDIA's own CUDA images already name. The mount point, a link `/usr/local/bin/nvidia-smi` and one `ld.so.conf.d` file are in the upper layer; no image layer is changed. The directory holds NVIDIA's libraries only and never a C library, so it can be on a library path without replacing a library of the image.
- Workload: `PATH` and `LD_LIBRARY_PATH` get the two directories appended after the image's own entries.
- SSH sessions and other users do not inherit that environment: PID 1 runs the image's own `ldconfig` after the root switch. An image without `ldconfig` (musl) has only the environment.
- Not chosen: `libnvidia-container` as in `oci-chroot` (the carrier has no container runtime, and it places files inside the image's own library directories); binding each library into the image's own library directory (needs to know that directory for every image); the environment alone (lost in SSH sessions).

**Hub: a profile bound to a carrier.** A carrier record that also names `gpu_driver_version` and `disk_bytes` is a GPU carrier. A GPU profile whose `image_id` is that carrier and whose `driver_version` is that driver is bound to it. `gpu_profile` with `oci-root` is admitted only for such a profile, with the request's carrier and flavor, for a project the profile lists; everything else is refused before quota is read. `oci-chroot` GPU profiles are the ones whose image is a base image and are not touched. The guest receives the driver version and the device count only.

**Capacity.** The driver partition is taken off what the Hub counts on of the boot volume, in full.

## Local

- Linux KVM and Apple Silicon VZ already have OCI-root implementations. They keep their own runtime.
- What is shared is the contract: image selection, readiness and SSH behaviour. A common acceptance test runs the same image in each environment and compares results.
- Local `cloud-image` runs stay available as the second track.

## Risks

| Risk | Handling |
|---|---|
| Images expecting systemd, udev or cron | Document; report unsupported entrypoints instead of hanging |
| Large images make first boot slow over HTTPS | Phase 4 adds Cinder snapshot clones, already exercised by the concurrent-deployment experiment |
| Kernel updates | Carrier versions are pinned; new instances move, existing ones keep theirs |
| Workload runs as root next to PID 1 | Same trust level as today: the VM is the boundary |
| GPU carrier's kernel is older than the CPU carrier's (6.8.0-134 against -147), because the archive has no 535 modules for newer ABIs | Separate variant with its own pins; move both when a driver branch with current modules has computed on both cards |
| GPU step verified in emulation only up to the kernel's refusal to initialise without a device | First hardware run is task 4.1b; every later step fails closed with its own code |
| A GPU instance whose GPU is missing after a reboot can only say so on the console (the result was acknowledged) | Documented; a Hub-visible state needs a report channel that outlives the bootstrap capability |

## Acceptance

The local TCG harness verifies parts of 1, 2 and 4 against a local metadata/HTTPS stand-in. Offline Hub golden tests verify 3. The cloud comparison below is still required for the same published image launched in both modes:

1. `oci-root`: `/` is OverlayFS and has the same identity as `/proc/1/root`; `/etc/os-release` is the image's.
2. SSH lands in that root; a file written over SSH is visible to the workload and the reverse.
3. `oci-chroot` behaviour and stored rows are unchanged.
4. Readiness, restart, stop, reboot and delete work; Nova and Cinder resources are absent afterwards.
5. A service stays up beyond 3600 seconds.
6. Memory of PID 1 and time to ready are recorded for both modes.
