# Design: OCI-root instances next to oci-chroot

Status: draft, 2026-12-22. Nothing here is implemented or live-qualified.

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
2. PID 1 mounts pseudo-filesystems, brings up the NIC with DHCP, reads Nova metadata.
3. It validates the spec, downloads each layer from the Hub with the single-use capability and checks size and SHA-256. Bytes go to the boot volume.
4. It mounts SquashFS layers read-only and composes OverlayFS with the upper on the boot volume.
5. It moves the pseudo-filesystems and switches the actual root (`switch_actual_root` in `nova_ceph_boot.py` is the reviewed precedent).
6. It starts SSH, then the workload, runs the readiness probe and reports.
7. It stays as PID 1: reaps children, forwards output to the console, applies the restart policy, handles ACPI shutdown.

Failure before step 6 reports `error` through the existing result endpoint and prints a bounded reason on the console. It never falls back to `oci-chroot`.

## Decisions

**Carrier is generic.** The existing carrier embeds a per-run seed and must not be published. The new one contains no secrets, is built once per kernel version, pinned by digest in Hub configuration like today's qualified base images, and reused by every instance.

**PID 1 language.** Reuse the tested Python in the initramfs for the first phase, because the assembly, supervision and evidence code already exists. Measure its memory against the 15.4 MiB of `runner.py`. The freestanding C init in `guest/stage1` is a local KVM design with a no-NIC contract, so it is not a drop-in replacement.

**SSH.** Images usually have no SSH server. The carrier supplies a static server from an internal path and PID 1 starts it inside the new root.
- Key: the Nova key pair only. No passwords.
- User: the image's root, because arbitrary images have no `ubuntu` account. An explicit image user can be allowed later.
- Shell: the image's own. For images without a shell the carrier's BusyBox is offered at an internal path, clearly labelled as not part of the image.
- Host keys: generated at first boot, kept in instance state, printed on the console so clients can pin them.

**Internal files.** Tools and state live under one reserved directory. An image that already contains that path is rejected before any allocation, not silently hidden.

**DNS and identity.** PID 1 writes `/etc/resolv.conf`, `/etc/hosts` and `/etc/hostname` in the upper layer only.

**Reboot.** Nova reboot must return to the same upper. The single-use capability is spent by then, so the validated spec and layer bytes are retained on the boot volume and re-verified, as `oci-chroot` dev instances do.

## GPU

OCI images carry no kernel or driver. A GPU carrier variant ships a driver built for its kernel; PID 1 loads it and injects the matching user libraries. Precedent: the external-SDK experiment of 2026-11-02 computed with CUDA on an RTX 2000 Ada after an initramfs root switch. That did not go through the public Hub API, and it was one GPU model.

GPU stays out of phase 1. Until phase 3 is qualified, `gpu_profile` with `oci-root` returns 422.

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

## Acceptance

For the same published image, launched in both modes:

1. `oci-root`: `/` is OverlayFS and has the same identity as `/proc/1/root`; `/etc/os-release` is the image's.
2. SSH lands in that root; a file written over SSH is visible to the workload and the reverse.
3. `oci-chroot` behaviour and stored rows are unchanged.
4. Readiness, restart, stop, reboot and delete work; Nova and Cinder resources are absent afterwards.
5. A service stays up beyond 3600 seconds.
6. Memory of PID 1 and time to ready are recorded for both modes.
