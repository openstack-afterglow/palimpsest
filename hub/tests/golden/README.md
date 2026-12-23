# Recorded `oci-chroot` behaviour of `origin/dev`

`oci_chroot_origin_dev.json` holds what `origin/dev` at the commit named in its
`recorded_from_commit` field produced for the cases in
`../test_oci_chroot_compat.py`: hashes and lengths of the rendered cloud-init
user data and guest runners, and for whole create requests the request digest,
the stored `spec_json`, the Cinder and Nova create arguments and the hash of the
user data handed to Nova.

It was recorded by running the test file against an unmodified export of that
commit, not against the code it now checks:

```sh
REF=$(mktemp -d)
git archive origin/dev | tar -x -C "$REF"   # tests/kvm asset metadata warnings are unrelated
cp hub/tests/test_oci_chroot_compat.py "$REF/hub/tests/"
cd "$REF/hub"
PALIMPSEST_OCI_CHROOT_GOLDEN_RECORD=/tmp/golden.json \
PALIMPSEST_OCI_CHROOT_GOLDEN_COMMIT=$(git -C <checkout> rev-parse origin/dev) \
PYTHONPATH="$REF/hub/src:$REF/src" <checkout>/hub/.venv/bin/python -m pytest tests/test_oci_chroot_compat.py -q
```

Two recordings were byte-identical, and every file under `hub/src`, `hub/tests`
and `src/palimpsest_local` in the export matched its `origin/dev` blob.

Record again only when `oci-chroot` is changed on purpose, from the commit that
is then the reference, and say so in the commit message. A response key added
later is listed in `ADDED_PROJECTION_KEYS` with the value that means "unchanged"
instead of being recorded.

Changed on purpose since the recording, only the `gpu` entries (`create/gpu` user data, `render` runner and user data
`gpu`): 2026-12-24, `gpu_ldconfig()` in `instance_gpu_runtime.py`. Every other entry is still the first recording; a new
recording differed from it in nothing else but the added `runtime_mode` key.
