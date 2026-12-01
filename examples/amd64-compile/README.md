# amd64 source-compile example

Compiles a small Go program inside the build for an explicit `linux/amd64` target.

```sh
BUILDX_BUILDER=<existing docker-container builder> palimpsest build examples/amd64-compile \
  --frontend dockerfile --platform linux/amd64 --cache-mode local \
  --tag amd64-compile:example --output /tmp/amd64-compile.oci.tar
```

On an Apple Silicon host the compile step runs under QEMU user-mode emulation. A
successful build proves the artifact's architecture, digest, base and chain; it does
not prove execution on native amd64 hardware.
