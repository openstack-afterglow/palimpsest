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

A second variant with an NVIDIA driver partition is built from its own inputs with
`--variant gpu`: see [`../oci-root-carrier-gpu/README.md`](../oci-root-carrier-gpu/README.md). It
does not change what is built from this directory: the same lock gives the same `disk.raw` bytes
as before that variant existed. The harness below runs on either disk; it reads the carrier's
manifest, expects the state partition where that variant has it, and skips a case that is about the
other variant only.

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
while the boot volume is full, then the full volume reboots and space is freed),
`power-button-metadata-outage` (the power button while a reboot retries metadata that answers 503),
`ssh-key-rotation` (the metadata lists another key pair at the reboot: the old key is refused, the
new one accepted, a key the user added is kept) and `ssh-key-rotation-full-disk` (the same with a
full boot volume: the old key is refused, the workload runs, space is freed with the user's key and
the next boot installs the new key).
`hub-unresolvable` and `hub-refused` set the capability to expire after 150 s, because an unresolved
name and an unreachable Hub are now retried until then. A reboot is judged by its own part of the
DHCP, DNS and metadata logs. This is not KVM, does
not exercise real Nova/Cinder, and is not a performance benchmark.

With an existing harness image, `--fixtures <path>` skips registry fixture preparation. For each
image name the directory must contain `<name>/image.json` and `<name>/layers/<sha256>.squashfs`.
The harness checks sizes and digests and copies the records, not the private bootstrap inputs,
into the evidence. Use this option to repeat boots from the same fixture image bytes.

## The workload's `/run`

Before switching roots on every boot, the carrier seeds a fresh `/run` tmpfs from the composed
image's `/run` directory. For example, MariaDB finds `/run/mysqld` with the image's numeric
owner and permissions. A reboot or hard reset discards only what was written to the tmpfs itself,
such as a PID file in `/run/mysqld`; the next boot seeds the image's content again. A seeded
symlink can point outside `/run`, for example to `/var/lib/app`: what is written through it lands
on the persistent root and stays. A standard `/var/run -> /run` link just works. A missing `/run`
gives an empty tmpfs; a `/run` that is itself a symlink or other non-directory gives the same
result, without reading its target.

The mount itself is always owned by root with mode 0755, whatever owner and mode the image's
`/run` directory has, so that a non-root workload can reach what is below it. Everything below
keeps its own numeric owner and mode.

The seed copies directories, regular files and symlinks with numeric ownership and mode (Linux
symlinks have fixed mode). Links are copied as links, not followed; hard links become independent
files, and xattrs/ACLs are not copied. An entry with a POSIX access ACL is seeded with its owner's
permissions only (no group or other bits): its group bits are the ACL's mask, and copying them
without the ACL would give access that the ACL refuses. A directory's default ACL is dropped.
Devices, sockets and FIFOs are skipped. Including skipped entries, the limit is 4096 entries, 64
directory levels below `/run`, and 16 MiB of file contents and link targets.

A `/run` beyond a limit or a copy error never stops the boot, neither the first one nor a reboot.
The partial copy is removed, the workload starts with an empty `/run`, and the console log has
one line: `run-seed seeded=0 code=run_seed_limit` (a limit) or `code=run_seed_failed` (anything
else). A workload that needs a directory there must then create it itself. The limits are not
quotas on the running workload.

The mount remains `nosuid,nodev`. The initramfs-only DHCP script and its temporary resolver file
are removed before seeding; installed resolver configuration remains in `/etc/resolv.conf`.

## Orderly shutdown

PID 1 sends the image's declared OCI `StopSignal` (such as SIGINT or SIGQUIT) to the process it
started, the leader, and to nothing else, as Docker does. If the boot spec contains no signal, the
leader's whole process group gets SIGTERM, as before. PID 1 then waits at most 10 seconds for the
leader. When the leader has exited or the time is over, what is left of its group gets SIGKILL;
the existing kill/reap grace follows. SSH and remaining processes are stopped with SIGTERM first,
not the image's signal.

Because only the leader gets a declared signal, a shell wrapper must hand its place to the server
with `exec` (`exec mariadbd "$@"`) or forward the signal itself. A shell that waits for a child
in the foreground does not pass the signal on, and the child is killed without a clean stop.

A stop is graceful only if the leader acts on the signal. A declared SIGKILL ends it at once, and
a declared SIGSTOP only suspends it; a signal that the leader ignores does nothing. In the last
two cases SIGKILL follows after the 10 seconds.

The new disk accepts old v1 user data and uses SIGTERM if the optional signal is absent. A new
Hub sends the field only for a content pin marked `"supports_stop_signal": "true"` (see the
[operator configuration](../../docs/install.md#oci-root-stop-signal)). Old disks must keep unmarked pins.
Previously completed image jobs without StopSignal provenance continue to use SIGTERM. To get the
image's declaration, build/import it with the updated image worker and launch a new instance with
a rebuilt carrier and an updated Hub. Rebooting an existing volume does not change its retained
spec or replace its initramfs.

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
  configuration. It uses a reply only if it answers the question that was sent (transaction id,
  name, type, class), follows CNAME records from that name for at most 8 hops and takes addresses
  only from the name the chain ends at; a truncated or malformed reply is discarded as a whole.
  TLS verifies the Hub's name on every connection, whatever address was found.
- **The Hub's address changes.** After three Hub calls (or layer attempts) in a row without an
  answer the addresses found earlier are given up: every later call asks the DHCP name servers
  first, once and within its own deadline, and falls back to the former addresses if they say
  nothing.
- **Hub does not serve a layer.** No connection, a timeout, a transfer that ends early and the
  statuses 5xx, 408, 425, 429 are `layer_download_unavailable` and retried the same way until the
  expiry (`retry stage=layers`). Any other status, a declared size other than the layer's, too many
  bytes or a local write error (`layer_download_failed`), a wrong digest
  (`layer_digest_mismatch`) and a Hub certificate that does not verify (`hub_certificate_invalid`:
  unknown issuer, another name, expired, or a guest clock outside its validity) fail the boot at
  once. Each attempt runs in a child of PID 1 that is killed when the capability expires, however
  slowly the Hub sends (`layer_download_deadline`).
- **Truncated DNS replies.** For Hub lookups the guest asks the DHCP name servers for A/AAAA over
  UDP, including after the root switch. It discards replies marked truncated and does not retry
  over TCP. Use a resolver and Hub name whose address/CNAME answers fit in UDP; a name that only
  resolves over TCP will not work on this path. The image's own resolver is not changed by this limit.
- **Power button while booting.** Between retries of DHCP, metadata, the Hub's name and layers PID 1
  reads the power button: `power-button pressed=1 stage=…`, remount read-only, power off. It is
  also read while a layer is downloaded (the download is stopped and its partial file removed). A
  press during a running helper (one DHCP attempt takes up to 25 s) or while a downloaded layer is
  hashed is handled at the next wait.
- **Boot volume full or read-only when the Hub acknowledges.** The acknowledgement is kept and only
  the write of `result.json` is repeated (2 s doubling to 60 s): `result-state recorded=0`, later
  `recorded=1`. The workload is not touched and the Hub is not asked again. A reboot in that state
  still starts the verified workload (the replay is acknowledged again) and keeps the SSH keys of
  the last boot (`ssh-keys updated=0`), so that space can be freed over SSH, unless Nova lists
  other keys by then (next section). A first `ready` result can still not be decided without a
  writable state partition.
- **Hub accepts a connection and does not answer.** Every Hub call of PID 1 has a total deadline of
  30 s: in the supervision loop, at the replay during boot and at the error report of a failed
  boot (`hub-call timeout=1 seconds=30`). A layer download attempt is bounded per socket operation
  (30 s) and as a whole by the capability's expiry, at which its child process is killed.
- **No process for a Hub call** (`hub-call started=0`): counted as no answer; a result is tried again
  with its doubling delay, a restart report is dropped.
- **Supervision itself fails.** The command and its session are stopped, if need be killed and
  reaped directly (`command-stopped reason=supervision_failed`), and PID 1 holds. A held PID 1
  never leaves a workload running that nobody reads, restarts or reports.


**The command has to stay in the foreground.** When its first process exits, the rest of its process group is
killed, as in a container: `server &` followed by `exit 0` ends the server too.

## SSH keys when Nova lists other keys

PID 1 writes the instance's Nova keys to root's `authorized_keys` and records the normalized
root home and managed keys in `/.palimpsest/state/ssh/nova_keys`. The decoded public key identifies
managed entries, including lines edited to have options, comments or different whitespace. Other
keys the user added stay. An old record without a home is bound to the current home on update. If
an already bound home changes, restore the recorded home before rebooting for SSH: the guest does
not migrate keys or forget possible revocations in the old home.

A line that contains a withdrawn key goes as a whole, also when it is a comment or has other text around the key. A reboot records the union of old and new keys, replaces `authorized_keys`, then shrinks the
record. The private writer removes stale temporary names before exclusively opening a new file;
it never opens an image's FIFO or hard link as its temporary file. If the volume is full or
read-only, or a read fails:

- With a trustworthy record and no revoked keys, the guest can start SSH with the existing file
  (`ssh-keys updated=0`), even if it exceeds 1 MiB. It does not replace an incompletely read file,
  including an early EOF before the stated size even if the last line appears complete.
- With a revoked key and no space for a replacement, the guest tries to turn each matching line
  into a comment in place. It starts SSH only after a complete reread proves the revoked identities
  are absent (`ssh-keys updated=0 revoked=removed`). It cannot install a new identity without
  first recording it; free space and reboot to finish the update.
- A revoked identity that might remain, a home mismatch or an untrustworthy record leaves SSH off
  (`ssh available=0 reason=revoked_key_not_removed`). The workload still runs. Make the state
  writable, repair the affected path or restore the recorded home before retrying. The guest never
  uses an unreadable record as a first-boot signal.

`ssh-keys updated=1 record=0` means the file was updated and the record still includes an old key;
the next boot can finish shrinking the record.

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
- **A full volume and a new Nova key and no key of the user's**: the old key is removed, the new
  one cannot be recorded, so nobody can log in until the volume has space (see above). The
  alternative, adding a key that the record does not name, is how a withdrawn key used to survive.
- **Leftover children of a command that exited**: PID 1 sends one SIGKILL to the command's process
  group after the command itself was collected. If that group is already empty its number can have
  been reused by an unrelated group (an SSH session); the window
  lasts from collecting the command until its remaining output is drained (about 3 s), or until
  shutdown when the workload is not restarted, and is not closed.
