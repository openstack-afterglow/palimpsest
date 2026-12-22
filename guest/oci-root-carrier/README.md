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
hub/.venv/bin/python scripts/run_oci_root_carrier_tcg.py --carrier <that dir>
```

`build` runs without network in a container of the pinned image and writes `disk.raw` (MBR, GRUB
for BIOS, `PAL-BOOT` ext2 with kernel and initramfs, a minimal `PAL-STATE` ext4 that PID 1 grows),
`initrd.img`, `vmlinuz`, `pins.json` and `manifest.json`. The archives are cached under
`~/.cache/palimpsest-oci-root/debs` and verified against the lock on every build.

Changing a package means: edit `packages.json`, run `resolve`, review the lock diff, rebuild and
boot. Nothing here is uploaded anywhere, and no carrier is qualified for a cloud yet.
