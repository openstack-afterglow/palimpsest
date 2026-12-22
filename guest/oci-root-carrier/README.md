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
`initrd.img`, `vmlinuz`, `pins.json` and `manifest.json`. The archives are cached under
`~/.cache/palimpsest-oci-root/debs` and verified against the lock on every build.

Changing a package means: edit `packages.json`, run `resolve`, review the lock diff, rebuild and
boot. Nothing here is uploaded anywhere, and no carrier is qualified for a cloud yet.

The harness uses disposable Alpine and Ubuntu layers and local metadata, DHCP/DNS and HTTPS
stand-ins. Its boot containers run with no Docker network. It serializes local runs and performs
one full-emulation x86_64 QEMU boot at a time (`-accel tcg`, guest machine `pc`). A suite writes
`summary.json` and, in each case directory, a check-by-check `summary.json`, serial logs and
stand-in service records. Use `--cases name[,name...]` to select a subset. This is not KVM, does
not exercise real Nova/Cinder, and is not a performance benchmark.

With an existing harness image, `--fixtures <path>` skips registry fixture preparation. For each
image name the directory must contain `<name>/image.json` and `<name>/layers/<sha256>.squashfs`.
The harness checks sizes and digests and copies the records, not the private bootstrap inputs,
into the evidence. Use this option to repeat boots from the same fixture image bytes.
