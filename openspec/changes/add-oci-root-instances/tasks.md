# Tasks

Development starts after the current-mode experiments finish. Each live step needs its own approval, except where the owner has already granted it.

## 1. API and admission (offline)
- [ ] 1.1 `runtime_mode` on the instance request, default `oci-chroot`; rows without it read as `oci-chroot`
- [ ] 1.2 Refuse `oci-root` with GPU or cluster profiles, `application` layers, or no configured carrier
- [ ] 1.3 Reject images that contain the reserved internal path
- [ ] 1.4 Regression: unchanged `oci-chroot` requests produce byte-identical user data

## 2. Guest and carrier (offline, then local KVM)
- [ ] 2.1 PID 1: network, metadata, HTTPS layer fetch, verification, overlay, root switch
- [ ] 2.2 Supervision: readiness, restart, output, shutdown, reports
- [ ] 2.3 SSH in the composed root
- [ ] 2.4 Credential-free carrier builder with pinned inputs
- [ ] 2.5 Reboot with retained state
- [ ] 2.6 Local KVM boot test of the carrier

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
