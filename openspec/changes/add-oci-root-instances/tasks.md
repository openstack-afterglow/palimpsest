# Tasks

Development starts after the current-mode experiments finish. Each live step needs its own approval, except where the owner has already granted it.

## 1. API and admission (offline)
- [x] 1.1 `runtime_mode` on the instance request, default `oci-chroot`; rows without it read as `oci-chroot`
- [x] 1.2 Refuse `oci-root` with GPU or cluster profiles, `application` layers, or no configured carrier
      (GPU since 2026-12-23: admitted only for a profile bound to a GPU carrier, see 4.1a)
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

### Fourth review, `0bda88c..869deb1` (2026-12-23): P3 guest dispositions

No P1 or P2. The qualified disk of `869deb1` stays frozen for the canary. The changes below
have local unit-test evidence only. They do not qualify a rebuilt carrier for user enablement.

- [x] N1 **Fixed.** The Linux supervisor observes exits with `waitid(WNOWAIT)` and sends the
      group's final signal once while the leader is still an uncollected child. Neither shutdown
      nor restart backoff signals a reaped leader's group number.
- [x] N2 **Fixed.** A complete key record with no revoked identities permits SSH while leaving an
      oversized `authorized_keys` untouched, even on ENOSPC. With a revocation it stays off unless
      removal can be proved; the guest never replaces the file with a truncated prefix.
- [x] N3 **Accepted.** TLS certificate verification failure stays final on first boot. A bad trust
      root, hostname or clock needs operator correction; do not spend the bootstrap lifetime
      retrying a misconfigured trusted origin. Connection and transient HTTP failures still retry.
- [x] N4 **Accepted, documented.** The DHCP resolver path for the Hub is UDP-only, as already
      specified by the DNS stub. TC replies are never used in part. The operator must supply a
      resolver/origin whose A/AAAA chain fits in UDP; TCP-only resolution is not supported.
- [x] N5 **Fixed.** Match the Nova public key identity even on lines with comments, options or
      changed spacing; remove those lines on rotation, including the in-place full-disk path.
- [x] N6 **Fixed.** The record binds the normalized root home; legacy bare records acquire a home
      on a successful update. A mismatch disables SSH without touching either home's keys.
- [x] N7 **Fixed.** Unlink a stale temporary name and open with `O_EXCL`; a guest image's FIFO
      cannot block the writer and its hard link is not truncated.
- [x] N8 **Fixed.** Missing, unreadable, unsafe and oversized files are distinct. Early EOF
      relative to the reported file size is a read error, even if the prefix ends in a complete
      line. Incomplete reads never discard user keys. An untrusted record or unreadable key file
      with a revocation prevents SSH from starting; the workload is independent.
- [x] Intermittent power-key test: **Fixed test fragility.** Drive the timeout with a controlled
      clock and real pipe events, including a simulated late timeout return. The old single
      failure was not diagnosed; its suspected 0.35 s scheduler dependency is now gone.

Follow-up with separate approval (not run for this review):

- TCG rerun `alpine-lifecycle`, `early-exit`, `power-button-metadata-outage`, `full-state-disk`,
  `ssh-key-rotation`, `ssh-key-rotation-full-disk`, `ubuntu-ready`, and `no-shell` on rebuilt
  carrier bytes. For the GPU variant also rerun `gpu-requested`, `gpu-wrong-driver`,
  `gpu-driver-userspace` and `gpu-exposure-code`.
- Add TCG coverage for a leader exiting with a live same-group child on stop and restart, a
  >1 MiB `authorized_keys` with and without rotation on a full disk, decorated revoked keys on
  both disk paths, a changed home, a legacy record, a preseeded `.tmp` FIFO and read fault
  injection (EIO and early EOF on each SSH file). Check real Dropbear denies the old key (or
  never listens) before asserting the new key and unrelated user keys work. Exercise the UDP
  truncation limit and final TLS rejection.
- OpenStack: the CPU-only boot of the GPU carrier below, then section 3 (real Nova key changes,
  Cinder ENOSPC, hard reboot and ACPI stop) and the relevant GPU boot/reboot checks against the
  new disk, including the missing-device diagnostic and absolute tool path. No new KVM, TCG or
  cloud result is implied by the unit pass.

## 3. First OpenStack qualification, CPU
- [x] 3.1 Upload one private carrier image (final CPU and GPU carriers, 2026-12-26)
- [ ] 3.2 Run the acceptance list for one image in both modes
- [ ] 3.3 Python, PostgreSQL, Grafana and WordPress in `oci-root`
- [ ] 3.4 Concurrent deployment, both modes: `oci-root` 4 and 10 at once done 2026-12-26; not compared with `oci-chroot` under the same conditions

## 4. Extensions
- [x] 4.1a GPU carrier variant, guest GPU step and Hub admission (offline and local TCG without a GPU; below)
- [x] 4.1b One-card CUDA qualification on an RTX 3060 and on a GTX 1080 Ti; done 2026-12-24 on both cards, final GPU carrier so far on the RTX 3060 only
- [ ] 4.2 Cinder snapshot clones as layer transport
- [ ] 4.3 Common acceptance test for KVM, Apple Silicon and OpenStack
- [ ] 4.4 Kolla settings, documentation, release

### GPU carrier and admission, 4.1a (2026-12-23, local only; no GPU computation)

Owner requirement of 2026-12-23: an unmodified CUDA PyTorch image computes on a GPU as the VM's root,
on an RTX 3060 or a GTX 1080 Ti, with one driver branch. What exists now is the carrier disk and the
Hub code for that run. **No GPU was used and nothing was computed.**

- [x] Inputs `guest/oci-root-carrier-gpu`: kernel 6.8.0-134-generic with NVIDIA 535.309.01
      (`linux-objects-nvidia-535`, `linux-signatures-nvidia`, `libnvidia-compute-535`,
      `nvidia-utils-535`) from one snapshot, pinned by SHA-256. Not the CPU carrier's 6.8.0-147: the
      archive has no 535 modules for it
- [x] Builder `--variant gpu` (`b9a292f`): signed modules linked by the package's own script, version,
      `vermagic`, signature and unresolved symbols checked; driver as a SquashFS partition, nothing of
      it in the initramfs; `source.json` with versions, digests and the Hub's carrier keys. Two builds
      from one clean commit are byte-identical. The CPU carrier still builds to the bytes of `869deb1`
- [x] Guest `hub_instance_gpu.py` (`b9a292f`): partition digest, mount, `nvidia` and `nvidia_uvm`,
      driver version and exact device count, device nodes, `nvidia-smi`, read-only bind at
      `/usr/local/nvidia`, the image's `ldconfig`, workload environment; sixteen `gpu_*` codes; the
      same on every boot; without `spec.gpu` the CPU boot
- [x] Hub (`f625818`, `594883e`): carrier record with `gpu_driver_version` and `disk_bytes`; a GPU
      profile bound to it by `image_id` and `driver_version`; every mismatch refused before the quota
      read; the driver partition taken off the capacity; a raw carrier image of another size refused;
      `oci-chroot` GPU rows, profiles and golden tests unchanged; CLI sends `--gpu-profile` with `oci-root`
- [x] TCG without an NVIDIA device (`454eb94`): 25 of 25 cases, 320 of 320 checks on the GPU disk; 3 cases,
      36 of 36 checks on the CPU disk of the same commit. The later case `gpu-exposure-code` (the
      carrier's own expose, `ldconfig` and device-node code, called over SSH): 21 of 21 checks, run once
- [ ] 4.1b: load the driver on a real card, compute with CUDA from the workload, from an SSH session
      and as a non-root user, reboot, on an RTX 3060 and on a GTX 1080 Ti. Open before that: KVM and
      Nova passthrough with kernel 6.8.0-134; whether 535 wants the GSP firmware on the RTX 3060 (not
      on the disk); the SquashFS size and the `/usr/local/nvidia` use of a real CUDA image
- [ ] Hub `resume` after `stop` stays refused for GPU rows (`restorable` excludes them, as for
      `oci-chroot`); a Nova reboot is what the guest supports. The `resume` decision is not
      applicable to this guest review; it remains open for Hub lifecycle handling.
- [x] **Accepted guest limit:** a missing GPU on an acknowledged reboot is console-only. The
      guest fails closed before the workload and cannot send a second bootstrap result. A
      durable Hub status channel needs a separate capability and Hub contract; no guest-only
      change fakes that state. Operators must use the serial console for this diagnosis.

Evidence: `~/.cache/palimpsest-oci-root/evidence/gpu/` (`final`, `final-cpu`, `checks.log`,
`regression-before-change.log`); disk `~/.cache/palimpsest-oci-root/out/gpu-final/`.; `exposure1`.

Independent review of these commits (2026-12-23): no P1. Open before users can select it, besides the above:
- [x] Live gate (not a guest code change): boot the GPU carrier without a GPU request on Nova [done 2026-12-26, final GPU carrier]
      (kernel 6.8.0-134). Keep open: TCG and the later CUDA runs do not prove this Nova path.
- [x] **Accepted guest limit:** the image owns the SSH session's `PATH`. The GPU README now
      documents `/usr/local/nvidia/bin/nvidia-smi` as the stable absolute invocation; no promised
      bare command or change to the image's shell policy. Check the absolute path in TCG and Nova.
- [ ] `granted` in `instance_oci_root.py` also counts audio aliases; refuse a GPU carrier image
      that is not raw. Not applicable to this guest review: both are Hub admission checks.
- [x] **Fixed in documentation:** the GPU README defines review triggers, moving the kernel and
      driver as a pinned set, qualification before promotion, and when to withhold the carrier.
      No pin, artifact or deployment changed.

Building a CUDA image in the Hub worker (2026-12-23) met two limits of the layer intake, both fixed: 300 s per
layer including the replay of the layers below it (`9c5db9a`), and metadata counted three times (`ffe9dcd`).
It also needs more scratch than the worker's 4 GiB default: 24 GiB was too small for
`pytorch/pytorch:2.8.0-cuda12.6-cudnn9-runtime`.

Attempt 4 with both fixes reached layer conversion and ran into the 3600 s build limit (the code maximum): the worker
waited for its Ceph-backed scratch volume about 80 % of the time (`/proc/pressure/io`) and used 2 min 41 s of CPU in 24 min.

Build worker defects found there (2026-12-24; affect the released worker too, not only `oci-root`):
- [x] cleanup after the timeout exceeded its own 60 s because unmounting waited for the storage, the worker halted and its
      container restarted. The restarted container has another private cgroup root, so `cleanup_image` refuses the ledger
      (`root_inode` differs: "invalid image cgroup ledger") at every start. The worker loops, the loop device stays attached,
      and the Hub job stays `building`. Accept a ledger whose cgroup provably no longer exists (for example by boot id and
      container identity), and give cleanup a limit that fits slow storage. Implemented locally:
      changed boot or global cgroup-v2 `ESTALE` for the exact old worker-root inode; live or
      unverifiable roots halt, and a proven dead worker's PID records are never used for signaling.
      Cleanup has a separate 600 s budget (240 s for cgroup drain, 300 s per exact loop detach).
      A disposable Linux Docker test
      exercised same-root cleanup, refusal while the old private root was still live, and acceptance
      after its removal (new and legacy default-root ledgers); same-name replacements stayed untouched.
      No real worker, slow-volume loop detach, or live Hub job settlement was tested.

- [x] `tmpfs` is on the builder's list of scratch filesystems but can never work: `mke2fs` punches holes there, so the
      reserved-block test fails ("scratch formatting released reserved blocks", 16383888 of 16777216 blocks left; reproduced
      2026-12-24 on kernel 6.8 with mke2fs 1.47). Reproduced in local Docker (Linux 7.0.14-linuxkit,
      mke2fs 1.47.0, 393216 → 335760 512-byte blocks for a 192 MiB file with `nodiscard`). The builder
      now refuses it before allocation with `image_scratch_tmpfs_unsupported`; ext4/XFS full-allocation
      checks are unchanged.

First boot with a real GPU (2026-12-24, OpenStack, RTX 3060 and GTX 1080 Ti): driver loaded, `gpu ready=1`, then
`state_grow: command_failed` on both cards.
- [x] `sfdisk` refuses a disk with a mounted partition, and only a GPU boot has one (the driver partition). The table is now
      written without a re-read and the new length is given to the kernel with `BLKPG_RESIZE_PARTITION`. Reproduced and
      verified on a loop device. No local case could reach this: without a device the boot stops before it

`oci-chroot` with a GPU, same images (released code is affected too, `origin/dev` has the same line):
- [x] On an Ubuntu base `/sbin/ldconfig` is a shell wrapper. `nvidia-container-cli configure` cannot start it inside the image
      root, exits 0, and the image has no library cache: `nvidia-smi` there does not find `libnvidia-ml.so` and the boot ends
      with `gpu_vendor_command_failed`. The runner now passes `/sbin/ldconfig.real` where it exists
- [x] the runner discarded the stderr of every vendor command. It now drains it separately and
      logs recognized phrases from the last 2 KiB to the guest journal (`palimpsest-instance.service`),
      not to the Hub. It emits no raw stderr or environment values and keeps the existing Hub error
      codes. Local subprocess and golden tests passed; no real GPU guest was booted in this follow-up.

GPU qualification passed (2026-12-24, OpenStack, disposable test Hub, PyTorch 2.8.0+cu126, driver 535.309.01), one VM at a time:
- [x] `oci-chroot` and `oci-root`, each on an RTX 3060 and a GTX 1080 Ti: exact 2048x2048 matmul and cuDNN convolution, autograd
      error 2.5e-16, every tensor on `cuda:0`, CPU fallback refused
- [x] `oci-root` on both cards: the same check run again over SSH, the image is `/`, and all of it again after a hard reboot
- [ ] not covered: other cards, more than one GPU, the production Hub, runtimes longer than the check

Independent review of the closeout (2026-12-24), which ran the key parser of the pinned Dropbear on 300000 generated lines:
- [x] P1: Dropbear reads a key out of lines this code did not recognise (a single carriage return ends a line, a line past 4200
      bytes continues as a new one, characters outside the alphabet and `=` are skipped), so a key Nova had withdrawn stayed
      usable. 4120 of the 73563 accepted lines were missed. A line now goes when the key's characters are in it at all: 0 missed
- [x] an overwrite whose `fsync` failed was believed after a reread; SSH now stays off. A correct mode is no longer set again,
      so an unchanged key set works on a read-only volume
- [x] accepted and documented: the whole process group ends with the command's leader, as in a container
- [x] accepted: a changed home of root keeps SSH off even without a withdrawn key
- [ ] not run on Linux: `waitid` as PID 1 beyond the emulation cases, `chattr +i`, a power cut with a discarded page cache

Carriers of 0a0d90e on OpenStack (2026-12-26, disposable test Hub; the disks are byte-identical to the ones that passed the local suite):
- [x] first boot of both carriers without a GPU; `oci-root` on an RTX 3060: exact PyTorch results, again after a hard reboot
- [x] a key withdrawn from Nova (rebuild with another key pair, same boot volume) is refused after that boot and after a hard reboot,
      also where the file held it after a lone CR, behind an option and split by a tab; the new Nova key and the user's key work
- [ ] GTX 1080 Ti: Nova could not build the server, another VM holds one function of each of the two cards. Nothing of ours failed
- [x] such a server (`ERROR`, boot volume detached by Nova) could not be deleted through the Hub (409 for ever; released code too).
      Deletion now accepts the prepared, owned, `available` and unattached volume of an `ERROR` server
- not covered: the test Hub admits one application credential, so the rule that only people's tokens are accepted is not exercised

Final carriers of `0a0d90e` on OpenStack (2026-12-26, disposable test Hub):
- [x] CPU carrier: first boot, and the GPU carrier on a flavor without a GPU
- [x] Nova key rotation on one server: the withdrawn key is denied after the rotation and after another reboot, the new key
      and a key the user added are accepted
- [x] GPU carrier on an RTX 3060: exact PyTorch results before and after a hard reboot, 19 checks
- [ ] GTX 1080 Ti: Nova found no host while another VM held functions of both free cards; repeat when one is free
      (Nova gave a one-GPU VM 03:00.0 of one card and the audio function 04:00.1 of the other, so it blocks both)
- [x] an instance whose server Nova could not build is deleted through the Hub with its volume (`811cf3a`; was HTTP 409)
- [x] four instances at once: all computed. An earlier run failed because the driver did not follow `Retry-After` on a 503
- [x] ten at once with the Hub on MariaDB, as in production: 10 of 10 computed, ready after 198-273 s, no refused request; all ten
      ran on one host. With the Hub on SQLite it was 7 of 10: its single writer also serialises different instances and all
      three failures were lock timeouts

Hub defect found there (not specific to `oci-root`):
- [x] `preparation_refence` runs after the commit of an intent (`volume_create_uncertain`, `nova_create_uncertain`, ...) and before
      its provider call. A lock timeout there answered 500 and stranded the row: no volume was requested, yet a delete stays in
      `delete_volume_pending` and the row keeps counting towards the project's instance limit. The lock is now asked for
      three times, then the answer is the 503 with `Retry-After` of `sql_mutex`. Checked against a real MariaDB lock
- [x] a lock held longer than all three waits: the request takes its own unsent intent back when the row is unchanged, for the
      volume create, the server create and the volume delete. A replay of the create then starts it; a delete settles at once
- [x] the three waits of `ba2c483` could take 150 s on MariaDB (server default 50 s each), longer than a client or proxy waits.
      They are now `FOR UPDATE WAIT 15`; measured on MariaDB with the mutex held throughout
- [ ] still uncertain by design: the Hub process dies in that window, or another holder wrote to the row meanwhile

GPU and audio function (found with the GTX 1080 Ti, 2026-12-26):
- [x] cloud side, by the Afterglow work: the 1080 Ti flavors no longer ask for the audio function. Two one-GPU VMs run on the host
      with two cards, where one VM blocked both before
- [x] a GPU profile may list reduced alias forms (`pci_alias_alternatives`); without it the Hub refused the changed flavor (422)
