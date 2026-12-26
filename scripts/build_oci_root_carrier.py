#!/usr/bin/env python3
"""Build the Hub `oci-root` carrier disk from pinned Ubuntu 24.04 packages, in a local container.

    resolve   (network) turn guest/oci-root-carrier/packages.json into inputs.lock.json: the
              digest of the builder image, and every package archive with URL, size and SHA-256
    fetch     (network) download archives named by the lock into the cache; verify each SHA-256
    build     (no network) run `palimpsest_local.hub_instance_carrier_build` in a network-less
              linux/amd64 container of the pinned image; write disk.raw, initrd.img, manifest.json

`--variant gpu` (before the command) uses guest/oci-root-carrier-gpu instead: its own packages and
lock, a kernel and the NVIDIA driver built for it from that lock's `driver_snapshot`, and a disk
with a read-only driver partition. The CPU variant's inputs and output are not touched by it.

Only the local container engine is used: no cloud, no SSH, no upload, no credentials. The result
is unqualified until it has booted; see docs/testing.md, "OCI-root carrier".
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

REPOSITORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPOSITORY / "src"))

from palimpsest_local import hub_instance_carrier_build as build_module  # noqa: E402

INPUTS = REPOSITORY / "guest/oci-root-carrier"
VARIANTS = {"cpu": INPUTS, "gpu": REPOSITORY / "guest/oci-root-carrier-gpu"}
CACHE = Path(os.environ.get("PALIMPSEST_OCI_ROOT_CACHE", Path.home() / ".cache/palimpsest-oci-root"))
DOCKER = os.environ.get("PALIMPSEST_DOCKER", shutil.which("docker") or "/opt/homebrew/bin/docker")
SUITES = ("noble", "noble-updates", "noble-security")
_PACKAGE = re.compile(r"[a-z0-9][a-z0-9+.-]{0,127}\Z")

RESOLVE = r"""set -eu
rm -f /etc/apt/sources.list.d/*
: > /etc/apt/sources.list
for suite in $SUITES; do
 echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg check-valid-until=no] https://snapshot.ubuntu.com/ubuntu/$SNAPSHOT $suite main universe" >> /etc/apt/sources.list
done
apt-get update -q >/dev/null
mkdir -p /out/builder/partial /out/runtime
apt-get install --print-uris --no-install-recommends -y $BUILDER | grep "^'" > /out/builder.uris
apt-get install --download-only --no-install-recommends -y -o Dir::Cache::archives=/out/builder $BUILDER >/dev/null
cd /out/runtime
apt-get download --print-uris $RUNTIME | grep "^'" > /out/runtime.uris
apt-get download $RUNTIME >/dev/null
"""

# The kernel and its driver, from the lock's second snapshot. NVIDIA packages are in `restricted`.
RESOLVE_DRIVER = r"""set -eu
rm -f /etc/apt/sources.list.d/*
: > /etc/apt/sources.list
for suite in $SUITES; do
 echo "deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg check-valid-until=no] https://snapshot.ubuntu.com/ubuntu/$SNAPSHOT $suite main universe restricted" >> /etc/apt/sources.list
done
apt-get update -q >/dev/null
for role in runtime driver; do
 mkdir -p /out/$role
 cd /out/$role
 if [ "$role" = runtime ]; then names="$RUNTIME"; else names="$DRIVER"; fi
 apt-get download --print-uris $names | grep "^'" > /out/$role.uris
 apt-get download $names >/dev/null
done
"""

BUILD = r"""set -eu
cd /in/debs
sha256sum -c --quiet /out/builder.sha256
while read -r _ name; do dpkg-deb -x "$name" /; done < /out/builder.sha256
ldconfig
mkdir /work
exec python3.12 -B -c 'import sys; sys.path.insert(0, "/in/src"); from palimpsest_local import hub_instance_carrier_build as b; raise SystemExit(b.main(sys.argv[1:]))' \
 --lock /in/lock.json --archives /in/debs --work /work --output /out
"""


def docker(arguments: list[str], *, capture: bool = False) -> str:
    done = subprocess.run([DOCKER, *arguments], check=False, text=True, stdout=subprocess.PIPE if capture else None)
    if done.returncode:
        raise SystemExit(f"docker {arguments[0]} failed with status {done.returncode}")
    return done.stdout or ""


def limits(args) -> list[str]:
    return ["--cpus", str(args.cpus), "--memory", args.memory, "--platform", "linux/amd64"]


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def image_digest(reference: str) -> str:
    """The linux/amd64 manifest digest behind a tag, from the registry."""
    document = json.loads(
        docker(["buildx", "imagetools", "inspect", reference, "--format", "{{json .Manifest}}"], capture=True)
    )
    for manifest in document.get("manifests", []):
        platform = manifest.get("platform", {})
        if platform.get("os") == "linux" and platform.get("architecture") == "amd64":
            return manifest["digest"]
    raise SystemExit("no linux/amd64 manifest for " + reference)


def load_lock(path: Path) -> dict:
    return build_module.validate_lock(json.loads(path.read_text()))


def collect(scratch: Path, roles) -> list[dict]:
    """The archives one resolving container left in `scratch`, as lock records; copied to the cache."""
    packages = []
    (CACHE / "debs").mkdir(exist_ok=True)
    for role in roles:
        urls = {}
        for line in (scratch / f"{role}.uris").read_text().splitlines():
            url, name = line.split()[:2]
            urls[name] = url.strip("'")
        found = sorted(path for path in (scratch / role).glob("*.deb"))
        if {path.name for path in found} != set(urls):
            raise SystemExit(f"{role}: downloaded archives differ from the resolved list")
        for path in found:
            record = {"role": role, "file": path.name, "sha256": sha256(path), "size": path.stat().st_size}
            packages.append({**record, "url": urls[path.name]})
            shutil.copyfile(path, CACHE / "debs" / path.name)
    return packages


def resolve(args) -> int:
    request = json.loads((args.inputs / "packages.json").read_text())
    driver = request.get("driver", {})
    for name in (*request["builder"], *request["runtime"], *driver.get("runtime", ()), *driver.get("packages", ())):
        if not _PACKAGE.fullmatch(name):
            raise SystemExit("invalid package name " + name)
    digest = image_digest(request["builder_image"])
    scratch = CACHE / "resolve"
    shutil.rmtree(scratch, ignore_errors=True)
    scratch.mkdir(parents=True)
    repository = request["builder_image"].split(":")[0]
    docker(
        ["run", "--rm", "--name", "pal-ocir-resolve", *limits(args)]
        + ["-v", f"{args.ca_bundle}:/etc/ssl/certs/ca-certificates.crt:ro", "-v", f"{scratch}:/out"]
        + ["-e", "SNAPSHOT=" + request["snapshot"], "-e", "SUITES=" + " ".join(SUITES)]
        + ["-e", "BUILDER=" + " ".join(request["builder"]), "-e", "RUNTIME=" + " ".join(request["runtime"])]
        + [f"{repository}@{digest}", "bash", "-c", RESOLVE]
    )
    packages = collect(scratch, build_module.ROLES)
    extra = {}
    if driver:
        # The GPU variant: the kernel and the driver for exactly that kernel, from their own snapshot.
        shutil.rmtree(scratch)
        scratch.mkdir(parents=True)
        docker(
            ["run", "--rm", "--name", "pal-ocir-resolve", *limits(args)]
            + ["-v", f"{args.ca_bundle}:/etc/ssl/certs/ca-certificates.crt:ro", "-v", f"{scratch}:/out"]
            + ["-e", "SNAPSHOT=" + driver["snapshot"], "-e", "SUITES=" + " ".join(SUITES)]
            + ["-e", "RUNTIME=" + " ".join(driver["runtime"]), "-e", "DRIVER=" + " ".join(driver["packages"])]
            + [f"{repository}@{digest}", "bash", "-c", RESOLVE_DRIVER]
        )
        packages += collect(scratch, ("runtime", "driver"))
        extra = {
            "driver_snapshot": driver["snapshot"],
            "gpu": {"driver_version": driver["driver_version"], "module_directory": driver["module_directory"]},
        }
    epoch = int(datetime.strptime(request["snapshot"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC).timestamp())
    lock = {
        **extra,
        "schema": build_module.GPU_LOCK_SCHEMA if driver else build_module.LOCK_SCHEMA,
        "builder_image": {"reference": request["builder_image"], "platform": "linux/amd64", "digest": digest},
        "snapshot": request["snapshot"],
        "source_date_epoch": epoch,
        "kernel_release": request["kernel_release"],
        "packages": packages,
    }
    build_module.validate_lock(lock)
    args.lock.write_text(json.dumps(lock, indent=1, sort_keys=True) + "\n")
    shutil.rmtree(scratch)
    print(f"wrote {args.lock}: {len(packages)} archives, {build_module.lock_digest(lock)}")
    return 0


def fetch(args) -> int:
    lock = load_lock(args.lock)
    (CACHE / "debs").mkdir(parents=True, exist_ok=True)
    for package in lock["packages"]:
        target = CACHE / "debs" / package["file"]
        if not target.exists():
            temporary = target.with_name(target.name + ".part")
            with urllib.request.urlopen(package["url"], timeout=120) as response, temporary.open("wb") as output:  # noqa: S310
                shutil.copyfileobj(response, output)
            os.replace(temporary, target)
        if sha256(target) != package["sha256"] or target.stat().st_size != package["size"]:
            raise SystemExit("archive differs from the lock: " + package["file"])
    print(f"{len(lock['packages'])} archives verified in {CACHE / 'debs'}")
    return 0


def build_once(args, lock: dict, output: Path) -> dict:
    if output.exists():
        raise SystemExit(f"{output} exists; choose a new --output")
    output.mkdir(parents=True)
    builder = sorted({(p["sha256"], p["file"]) for p in lock["packages"] if p["role"] == "builder"}, key=lambda i: i[1])
    (output / "builder.sha256").write_text("".join(f"{digest}  {name}\n" for digest, name in builder))
    image = lock["builder_image"]
    before = build_module.source_state(REPOSITORY)
    docker(
        ["run", "--rm", "--name", "pal-ocir-build", "--network", "none", *limits(args)]
        + ["-v", f"{CACHE / 'debs'}:/in/debs:ro", "-v", f"{REPOSITORY / 'src'}:/in/src:ro"]
        + ["-v", f"{args.lock.resolve()}:/in/lock.json:ro", "-v", f"{output}:/out"]
        + [f"{image['reference'].split(':')[0]}@{image['digest']}", "bash", "-c", BUILD]
    )
    manifest = json.loads((output / "manifest.json").read_text())
    source = build_module.write_receipts(output, manifest, before, build_module.source_state(REPOSITORY))
    tree = "clean" if source["clean"] else "NOT CLEAN: this disk cannot be reproduced from the commit alone"
    print(f"source: commit {source['commit']} ({tree}); expected digest in {output / 'disk.raw.sha256'}")
    return manifest


def build(args) -> int:
    lock = load_lock(args.lock)
    fetch(args)
    first = build_once(args, lock, args.output)
    print(f"{args.output / 'disk.raw'} sha256:{first['disk']['sha256']} ({first['disk']['size']} bytes)")
    if args.check_reproducible:
        second = build_once(args, lock, args.output.with_name(args.output.name + ".again"))
        shutil.rmtree(args.output.with_name(args.output.name + ".again"))
        if second != first:
            raise SystemExit("the second build differs from the first")
        print("second build: identical manifest, disk and initramfs digests")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--variant", choices=sorted(VARIANTS), default="cpu")
    parser.add_argument("--lock", type=Path, help="default: inputs.lock.json of the variant")
    parser.add_argument("--cpus", type=float, default=2)
    parser.add_argument("--memory", default="3g")
    commands = parser.add_subparsers(dest="command", required=True)
    resolving = commands.add_parser("resolve")
    resolving.add_argument("--ca-bundle", type=Path, default=Path("/etc/ssl/cert.pem"))
    commands.add_parser("fetch")
    building = commands.add_parser("build")
    building.add_argument("--output", type=Path, required=True)
    building.add_argument("--check-reproducible", action="store_true")
    args = parser.parse_args()
    args.inputs = VARIANTS[args.variant]
    if args.lock is None:
        args.lock = args.inputs / "inputs.lock.json"
    return {"resolve": resolve, "fetch": fetch, "build": build}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
