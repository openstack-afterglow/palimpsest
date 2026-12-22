# oci-root carrier inputs

The Hub `oci-root` carrier is one generic, credential-free boot image per kernel version. Its
inputs are pinned here; the code is in `src/palimpsest_local/hub_instance_carrier{,_build}.py`.

- `packages.json`: what is asked for — the builder image tag, the `snapshot.ubuntu.com` timestamp,
  the kernel release and the package names for the build container (`builder`) and the guest
  (`runtime`).
- `inputs.lock.json`: what that resolved to — the `linux/amd64` manifest digest of the builder
  image and every `.deb` with its snapshot URL, size and SHA-256. The build reads only this file.

```sh
hub/.venv/bin/python scripts/build_oci_root_carrier.py resolve   # network; rewrites the lock
hub/.venv/bin/python scripts/build_oci_root_carrier.py build --output <new dir> --check-reproducible
nice -n 10 hub/.venv/bin/python scripts/run_oci_root_carrier_tcg.py --carrier <that dir> --evidence <new dir>
```

`build` runs without network in a container of the pinned image and writes `disk.raw` (MBR, GRUB
for BIOS, `PAL-BOOT` ext2 with kernel and initramfs, a minimal `PAL-STATE` ext4 that PID 1 grows),
`initrd.img`, `vmlinuz`, `pins.json` and `manifest.json`. Next to them (not inside the disk) it
writes `disk.raw.sha256`, the expected digest in `sha256sum -c` format, and `source.json`: the
commit, whether the working tree was exactly that commit before and after the build (`clean`),
and the lock digest. Only a `clean` build can be reproduced from its commit; qualify no other. The archives are cached under
`~/.cache/palimpsest-oci-root/debs` and verified against the lock on every build.

Changing a package means: edit `packages.json`, run `resolve`, review the lock diff, rebuild and
boot. Nothing here is uploaded anywhere, and no carrier is qualified for a cloud yet.

The harness uses disposable Alpine and Ubuntu layers and local metadata, DHCP/DNS and HTTPS
stand-ins. Its boot containers run with no Docker network. It serializes local runs and performs
one full-emulation x86_64 QEMU boot at a time (`-accel tcg`, guest machine `pc`). A suite writes
`summary.json` and, in each case directory, a check-by-check `summary.json`, serial logs and
stand-in service records. Use `--cases name[,name...]` to select a subset. Besides the image,
failure and lost-report cases there are `slow-metadata` (DHCP answers after 40 s, metadata says 503
for 25 s), `unresponsive-hub` (every PUT gets a reply that never ends), `lost-report-expired` (the
stored result is replayed after the capability expired; it waits about four minutes for that),
`nginx-stdout` (the official nginx image, which logs to `/dev/stdout`) and `stdout-as-user` (the
same names opened by a command that runs as `nobody`), `dns-outage-reboot` and
`dns-outage-reboot-pending` (the reboot gets a lease but no name service, with an acknowledged and
with a pending result; the name service returns later), `full-state-disk` (the Hub acknowledges
while the boot volume is full, then the full volume reboots and space is freed) and
`power-button-metadata-outage` (the power button while a reboot retries metadata that answers 503).
`hub-unresolvable` and `hub-refused` set the capability to expire after 150 s, because an unresolved
name and an unreachable Hub are now retried until then. A reboot is judged by its own part of the
DHCP, DNS and metadata logs. This is not KVM, does
not exercise real Nova/Cinder, and is not a performance benchmark.

With an existing harness image, `--fixtures <path>` skips registry fixture preparation. For each
image name the directory must contain `<name>/image.json` and `<name>/layers/<sha256>.squashfs`.
The harness checks sizes and digests and copies the records, not the private bootstrap inputs,
into the evidence. Use this option to repeat boots from the same fixture image bytes.

## Where the output of an instance goes

- **Nova console log**: only the carrier's own lines (`palimpsest-init: <event> key=value ...`,
  each bounded) and the SSH server's log. Use it to see why an instance did not become ready and
  to read the SSH host key. It never contains workload output.
- **Workload output**: stdout and stderr of the image's command, unchanged and in arrival order,
  in `/.palimpsest/state/log/workload.log` on the boot volume. At 16 MiB the file becomes
  `workload.log.1` (replacing the previous one), so at most 32 MiB are kept; a reboot appends.
  Read it over SSH as root, for example `tail -f /.palimpsest/state/log/workload.log`.
- **Result report**: the first 8192 bytes of each stream are sent to the Hub with the first
  result, as in `oci-chroot`, with the bootstrap capability redacted.

The log is not masked: it holds whatever the workload prints, and it stays on the instance's own
volume. If the volume is full the workload keeps running and the console says
`workload-log writable=0` once.

## What the guest does when something around it fails

- **Hub name does not resolve.** A first boot retries the lookup (1 s doubling to 15 s, `retry
  stage=origin`) until the bootstrap capability expires, then fails with `origin_unresolved`. On a
  reboot one failed lookup is `origin resolved=0 deferred=1` and the boot goes on: the workload
  starts, and each later Hub call (replay of a pending result, first result of a boot that had not
  decided one, restart reports) asks the DHCP name servers itself, A and AAAA over UDP. That stub
  uses no search list, no TCP fallback and no `/etc/hosts`; it never reads the image's resolver
  configuration.
- **Hub does not serve a layer.** No connection, a timeout, a transfer that ends early and the
  statuses 5xx, 408, 425, 429 are `layer_download_unavailable` and retried the same way until the
  expiry (`retry stage=layers`). Any other status, a declared size other than the layer's, too many
  bytes or a local write error (`layer_download_failed`) and a wrong digest
  (`layer_digest_mismatch`) fail the boot at once.
- **Power button while booting.** Between retries of DHCP, metadata, the Hub's name and layers PID 1
  reads the power button: `power-button pressed=1 stage=…`, remount read-only, power off. A press
  during a running helper (one DHCP attempt takes up to 25 s) is handled at the next wait.
- **Boot volume full or read-only when the Hub acknowledges.** The acknowledgement is kept and only
  the write of `result.json` is repeated (2 s doubling to 60 s): `result-state recorded=0`, later
  `recorded=1`. The workload is not touched and the Hub is not asked again. A reboot in that state
  still starts the verified workload (the replay is acknowledged again) and keeps the SSH keys of
  the last boot (`ssh-keys updated=0`), so that space can be freed over SSH. A first `ready` result
  can still not be decided without a writable state partition.
- **Hub accepts a connection and does not answer.** Every Hub call of PID 1 has a total deadline of
  30 s: in the supervision loop, at the replay during boot and at the error report of a failed
  boot (`hub-call timeout=1 seconds=30`). Layer downloads are bounded per socket operation (30 s)
  and by the expiry.
- **No process for a Hub call** (`hub-call started=0`): counted as no answer; a result is tried again
  with its doubling delay, a restart report is dropped.
- **Supervision itself fails.** The command and its session are stopped, if need be killed and
  reaped directly (`command-stopped reason=supervision_failed`), and PID 1 holds. A held PID 1
  never leaves a workload running that nobody reads, restarts or reports.

## When the Hub refuses a pending result

A `ready` result that the Hub has not acknowledged is sent again, byte for byte, for as long as
the instance runs. After the bootstrap capability expired the Hub acknowledges only a result it
already stored, so a refusal (4xx other than 408, 425, 429) then means the Hub calls the instance
failed, and the guest stops the workload and holds with `result_undelivered`.

One refusal is not taken for that. The Hub's 404 has no mark that tells it from a 404 or 403 of a
proxy in front of it, and stopping a healthy workload cannot be undone. The guest requires **five
refusals in a row whose first and last are at least 300 s apart**; any other outcome in between
(no answer, 5xx) starts the count again. The console says `result-refused expired=1 needed=5
seconds=300` at the first refusal of a run and `result ... refused=1 expired=1` when it is final.
This also holds after a reboot: the boot sequence does not decide on a refusal, it starts the
workload and leaves the count to the supervisor. A workload of an instance the Hub really failed
therefore runs for about five more minutes. The other option, a Hub-specific marker in the refusal,
would be exact but changes the guest-facing API; it was not chosen.

## Known limits

- **A stalled disk stalls PID 1.** The workload log, the result ledger and `boot.json` are written
  by PID 1 with ordinary blocking file I/O on the boot volume. A full or read-only volume is an
  error and is handled; storage that neither answers nor fails (a hung Ceph or iSCSI backend) is
  not: a write blocks in the kernel, and with it output forwarding, reaping, restarts, Hub calls
  and the power button, until the storage returns. This is not redesigned here.
