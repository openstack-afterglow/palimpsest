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

### Review follow-up of `73792e9` (2026-12-23, local only)

An independent review found no blocker for a supervised canary and listed what must be fixed before
`oci-root` is enabled for users. Each fix is its own commit with a regression test that failed
before it (`~/.cache/palimpsest-oci-root/evidence/n-review/regression-before-fix.log`):

- [x] N1 `a1a522e` DHCP and metadata retried with a 1 s to 15 s doubling delay: first boot 600 s
      while the expiry is unknown, then until `expires_at`; a reboot retries without a bound
- [x] N2 `da5441c` `resolv.conf`, `hosts`, `hostname` written by temp file and rename; a link in the
      retained root is replaced, never followed; a reboot warns and continues
- [x] N3 `928f8ba` `/dev/fd`, `/dev/stdin`, `/dev/stdout`, `/dev/stderr`; output pipes are owned by
      the workload user (TCG cases `nginx-stdout`, `stdout-as-user`)
- [x] N4 `3355f61` Hub admission: layers + writable + 256 MiB must fit in `boot_gib` minus 4 % minus
      256 MiB; tested for 2 to 64 GiB against the guest's own sum and measured ext4 free blocks
- [x] N5 `6707fc3` Hub calls run in a child of PID 1 with a 30 s total deadline
- [x] N6 `aed34f0` Hub answers 204 to an identical replay of the stored `oci-root` result after the
      expiry (same token, same body, row not deleted); `oci-chroot` and `hub/tests/golden` unchanged
- [x] N7 `f1629bd` workload output goes to `/.palimpsest/state/log/workload.log` (16 MiB, one
      rotation); the console gets carrier lines only; documented in `guest/oci-root-carrier/README.md`
- [x] P3 `4b64f69` `sethostname()`; `b13061c` only Nova keys are managed in `authorized_keys`, image
      files are read non-blocking and only when regular; `2e78f3a` a recorded one-shot command is not
      rerun, power button while holding, imports and `Runtime()` inside the guard, `RLIMIT_NOFILE`
      65536/1048576; `31cc841` builder writes `source.json` and `disk.raw.sha256`; `ac1a775` contract
      wording; `40d99d2` harness judges each boot by its own DHCP/DNS/metadata lines and adds
      `slow-metadata`, `unresponsive-hub`, `lost-report-expired`, `nginx-stdout`, `stdout-as-user`
- Not changed: "remove the capability from `boot.json`". The bootstrap capability was never written
  there (`RETAINED_KEYS`, asserted by unit test and by TCG); the separate restart-status capability
  exists only with `unless-stopped`, where every later restart report needs it.

Ran at `40d99d2` (clean tree): 218 `hub_instance_*` unit tests passed; Hub `test_instance_oci_root`,
`test_oci_chroot_compat`, `test_instances` 360 passed, 17 skipped; Ruff check and format, lane
manifest, working and staged architecture guard passed. Two fresh carrier builds are byte-identical
(`disk.raw` SHA-256 `796d3c2b939be9fd8558c9771ce6fbc1cb8d07184967f7bf8298898816d9c106`). The
TCG suite on that disk passed 16/16 cases, 197/197 checks, 25 boots
(`evidence/n-review/final/summary.json`). Still TCG and stand-ins only: 2.6 and section 3 stay open.

### Second review follow-up, `73792e9..2a313a4` (2026-12-23, local only)

Each fix is its own commit with a regression test that failed before it
(`~/.cache/palimpsest-oci-root/evidence/r-review/regression-before-fix.log`):

- [x] R1 `16faacf` an acknowledgement that cannot be written to `result.json` is kept and only the
      write is retried; a full volume still reboots into the verified workload with SSH; supervision
      that ends by exception terminates the command
- [x] R2 `ca3b8ce` the Hub's name: retried until `expires_at` on a first boot, deferred on a reboot
      (`origin resolved=0 deferred=1`, later calls ask the DHCP name servers); unavailable layer
      downloads retried until the expiry, wrong size or digest final
- [x] R3 `5b4e597` the power button is read during boot retries
- [x] R4 `61ebfa9` Hub: expired identical `oci-root` replay is 204 for stopped rows too, row unchanged
- [x] R5 `972e904` replay at boot and failed-boot report in a child with a 30 s total deadline
- [x] R6 `dac9014` a Hub call that cannot be forked is an unanswered attempt
- [x] R7 `980fb48` five consecutive refusals over 300 s after the expiry before a `ready` workload is
      stopped; decided by the supervisor, never at boot. Known limit documented: stalled storage
      stalls PID 1
- [x] harness `869418a` cases `dns-outage-reboot`, `dns-outage-reboot-pending`, `full-state-disk`,
      `power-button-metadata-outage`

Ran at `869418a` (clean tree): 625 passed, 18 skipped (`hub_instance_*`, `cli_contract`,
`hub_contract`); Hub 363 passed, 17 skipped; Ruff, lane manifest and architecture guard passed. The
carrier built from that commit (`disk.raw` SHA-256 `a208086a033e19b9d0563099af29b47d8311b01f8795a5023a5935d53359e36d`,
reproducible) passed the TCG suite once: 20/20 cases, 240/240 checks, 34 boots
(`evidence/r-review/final/summary.json`). R6, R7 and a failing supervision loop are unit-tested
only. Nothing was run on Nova or under KVM: 2.6 and section 3 stay open.

### Third review follow-up, `0bda88c` (2026-12-23, local only)

Each fix is its own commit with a regression test that failed before it
(`~/.cache/palimpsest-oci-root/evidence/s-review/regression-before-fix.log`):

- [x] S1 `a724c56` a Nova key that is no longer listed is removed from `authorized_keys` before
      SSH starts, in place if no new file can be written, or SSH is not started
      (`ssh available=0 reason=revoked_key_not_removed`) while the workload runs; the record grows
      before and shrinks after the file is replaced, so any stop is finished by the next boot;
      unchanged keys on a full volume still get SSH; the user's own lines stay
- [x] S2 `d961e8e`, `a31f7aa` a certificate that does not verify is final
      (`hub_certificate_invalid`); a layer download runs in a child that is killed at the expiry
      (`layer_download_deadline`) and the power button is read meanwhile
- [x] S3 `9e6d5ec` the DNS stub checks transaction id, question, owner and class, follows CNAME
      within 8 hops, discards truncated or malformed replies; the Hub's name is looked up again
      after three unanswered calls in a row
- [x] S4 `f4346f0` `_abandon()` signals no pid or group that was already collected and skips the
      forced kill when the orderly stop finished
- [x] harness `18cec8b` cases `ssh-key-rotation` and `ssh-key-rotation-full-disk`; `a7d53b8` and
      `869deb1` remove two races of the harness itself in `unresponsive-hub` (two full runs failed
      there and are kept as `evidence/s-review/final-attempt{1,2}`)

Ran at `869deb1` (clean tree): 657 passed, 18 skipped (`hub_instance_*`, `cli_contract`,
`hub_contract`); Hub 363 passed, 17 skipped; Ruff, lane manifest and architecture guard passed. The
carrier built twice from that commit (`disk.raw` SHA-256
`b643a41c837bbc7d5ae5aa58cc600fe380bc426a4713d0377361d07b637dacea`, byte-identical) passed the TCG
suite once: 22/22 cases, 272/272 checks, 39 boots (`evidence/s-review/final/summary.json`). Of S1 only
the rotation with a writable and with a full volume ran in TCG; the `revoked_key_not_removed`
branch, the cut points of a rotation, S2, S3 and S4 are unit-tested only. Author-reviewed, no
independent signoff yet. Nothing was run on Nova or under KVM: 2.6 and section 3 stay open.

### Fourth review, `0bda88c..869deb1` (2026-12-23): open P3 items

No P1 or P2. A supervised, disposable CPU canary and a merge with the feature off are not blocked.
The code and the qualified disk of `869deb1` stay frozen for the canary; these are fixed after it,
together with what the canary finds, and before users can select `oci-root`:

- [ ] N1 terminate a command's process group before the command is collected (`waitid`, `WNOWAIT`),
      once; today the group number is signalled after collection
- [ ] N2 (regression) a full volume and an `authorized_keys` over 1 MiB refuse SSH although no key
      was withdrawn
- [ ] N3 (decision) one certificate error ends a first boot; accept it or allow a few retries
- [ ] N4 (regression) a truncated DNS answer is discarded; retry over TCP or document
- [ ] N5 (decision) a Nova key line the user edited is no longer recognised as the Nova key
- [ ] N6 record the home directory with the key record
- [ ] N7 a FIFO at `authorized_keys.tmp` in the image blocks PID 1; unlink, then `O_EXCL`
- [ ] N8 one failed read of the key file or record must not discard the user's keys
- [ ] one unexplained single unit-test failure; suspected 0.35 s upper bound in the power-key test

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
