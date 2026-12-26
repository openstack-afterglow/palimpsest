## Why

The conventional Hub instance lane (`/v1/instances`) boots an unmodified Ubuntu guest and runs the layered workload in a private mount namespace plus `chroot` (`oci-chroot`). Measured on 2026-12-22, an SSH user of such a VM sees only the base OS: layer programs and files written by the workload are invisible, and the workload does not see files written over SSH. The owner's goal is that a Palimpsest VM's `/` *is* the composed image (OCI-root), on OpenStack and locally, while the current mode stays supported.

An OCI-root path already exists for Nova (`/v1/native-instances`, `nova_ceph_boot.py`), but it is an operator-granted experiment: CephFS lowers, a per-run carrier containing credentials, at most 3600 seconds, one command, no SSH.

## What Changes

- Add `runtime_mode` to `POST /v1/instances`: `oci-chroot` (default, unchanged) or `oci-root` (opt-in). Same image job, same published SquashFS layers, same lifecycle API.
- Add a reusable, credential-free Glance **carrier** image: kernel, initramfs and a small PID 1. Per-instance data comes from Nova metadata, as in the conventional lane.
- Deliver layers through the existing instance-bootstrap HTTPS capability. No CephFS grant and no per-launch operator approval.
- Run long-lived services without the 3600-second bound, with the existing readiness, restart and result contracts.
- Provide SSH that logs in to the composed root, using the Nova key pair.
- Later phases: GPU carrier variant, then Cinder snapshot clones as an alternative layer transport.

## Non-goals

- Removing or changing the default of `oci-chroot`.
- Replacing `/v1/native-instances`; its grants, custody and evidence rules stay as they are.
- Claiming hostile-tenant isolation or attestation.
- Running systemd from images that do not ship it.

## Impact

Hub `api/instances.py`, `services/instances.py`, `services/instance_bootstrap.py`, `config.py`; a new guest PID 1 and carrier builder in `src/palimpsest_local`; client/CLI option; Kolla setting for the qualified carrier image. No production change is part of this proposal.
