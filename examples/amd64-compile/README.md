# amd64 source-compile example

Compiles a small Go program inside a strict-offline build for an explicit
`linux/amd64` target. The Dockerfile uses two digest-pinned `--local-image` aliases:
`go-base` (Go compiler image) and `runtime-base` (final image).

Prepare both as OCI layouts that contain only the `linux/amd64` manifest (for
example `docker pull --platform linux/amd64 golang:1.23-alpine`,
`docker save --platform linux/amd64 -o x.tar …`, extract the tar, keep the amd64 entry in
`index.json`), then run against an existing local `docker-container` builder that was
created with `network=none`:

```sh
BUILDX_BUILDER=<existing network=none docker-container builder> palimpsest build examples/amd64-compile \
  --frontend dockerfile --platform linux/amd64 --offline --network none \
  --local-image go-base=/abs/go-layout@sha256:<amd64 manifest digest> \
  --local-image runtime-base=/abs/alpine-layout@sha256:<amd64 manifest digest> \
  --tag amd64-compile:example --output /tmp/amd64-compile.oci.tar
```

On an Apple Silicon host the compile step runs under QEMU user-mode emulation. A
successful build proves the artifact's architecture, digest, base and chain; it does
not prove execution on native amd64 hardware.
