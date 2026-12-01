# Source-compile example for the Apple Silicon -> linux/amd64 build path (M53-02).
# Strict offline build: both stages use digest-pinned --local-image aliases
# (`go-base`, `runtime-base`); RUN steps have no network.
FROM go-base AS build
WORKDIR /src
COPY go.mod main.go ./
RUN CGO_ENABLED=0 go build -trimpath -o /out/amd64-compile .

FROM runtime-base
COPY --from=build /out/amd64-compile /usr/local/bin/amd64-compile
CMD ["/usr/local/bin/amd64-compile"]
