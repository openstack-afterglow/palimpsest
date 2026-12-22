# Tasks

Development starts after the current-mode experiments finish. Each live step needs its own approval, except where the owner has already granted it.

## 1. API and admission (offline)
- [x] 1.1 `runtime_mode` on the instance request, default `oci-chroot`; rows without it read as `oci-chroot`
- [x] 1.2 Refuse `oci-root` with GPU or cluster profiles, `application` layers, or no configured carrier
- [x] 1.3 Reject images that contain the reserved internal path
- [x] 1.4 Regression: unchanged `oci-chroot` requests produce byte-identical user data

## 2. Guest and carrier (offline, local TCG, then local KVM)
- [x] 2.1 PID 1: network, metadata, HTTPS layer fetch, verification, overlay, root switch
- [x] 2.2 Supervision: readiness, restart, output, shutdown, reports
- [x] 2.3 SSH in the composed root
- [x] 2.4 Credential-free carrier builder with pinned inputs
- [x] 2.5 Reboot with retained state
- [ ] 2.6 Local KVM boot test of the carrier

The checked items are demonstrated in local x86_64 QEMU **TCG** with the pinned Ubuntu carrier,
Alpine/Ubuntu image layers and metadata, DHCP/DNS and HTTPS Hub stand-ins. Both 11-case suites
passed; see `~/.cache/palimpsest-oci-root/evidence/{final1,final2}/summary.json`:

- 2.1: DHCP and DNS, linked metadata, TLS layer fetch and digest verification, SquashFS/OverlayFS,
  real root switch and ext4 growth on emulated virtio-blk and virtio-scsi; bad digest fails closed.
- 2.2: readiness, output, reboot-safe reports, restart, child reaping and ACPI shutdown in the
  emulated guest; invalid user holds and an exited workload is never marked ready.
- 2.3: key-only SSH in the actual composed root on both Alpine and Ubuntu; Ubuntu forced commands
  use image Bash/libc, and an image with no suitable shell runs without SSH.
- 2.4: two independent builds are byte-identical; no credential marker or related filename was
  found in the raw disk and unpacked initramfs. The scan is a backstop; review the pins and inputs.
- 2.5: retained upper, host key and re-verified layers survive clean and hard reboots; a pending
  first result is replayed byte for byte after a hard cut without downloading layers again.
- 2.6 remains open. No KVM, real Nova metadata/config or virtio, GPU, or performance qualification.

## 3. First OpenStack qualification, CPU
- [ ] 3.1 Upload one private carrier image
- [ ] 3.2 Run the acceptance list for one image in both modes
- [ ] 3.3 Python, PostgreSQL, Grafana and WordPress in `oci-root`
- [ ] 3.4 Concurrent deployment, both modes

## 4. Extensions
- [ ] 4.1 GPU carrier and one-card CUDA qualification
- [ ] 4.2 Cinder snapshot clones as layer transport
- [ ] 4.3 Common acceptance test for KVM, Apple Silicon and OpenStack
- [ ] 4.4 Kolla settings, documentation, release
