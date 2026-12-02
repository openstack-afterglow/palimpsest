"""Exercise M53-03 against a disposable HTTPS Hub and synthetic Keystone."""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import os
import shlex
import socket
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import uvicorn
from smoke_package_capabilities import ROLE_EDGES, ROLE_NAMES, SyntheticKeystone
from sqlalchemy.ext.asyncio import create_async_engine
from test_packages import digest, encoded, image_archive, tar_bytes

from palimpsest_local.errors import ArtifactValidationError
from palimpsest_local.oci_layout import MEDIA_TYPE_LAYER_SQUASHFS, ContentStore
from palimpsest_local.oci_source import LocalArchiveSource, SourceCAS

AMD = "sha256:fd4facf710668b096cbe679aa713b2cb239ea0e63cef7473481d3d81ff656604"
ARCHIVE = "sha256:f154622e7f52902060f2c0d60dd532275c119210dedf29fc27d07c3a936340bd"
PROJECT, OWNER, READER = "a" * 32, "f" * 64, "c" * 32
WORKTREE = Path(__file__).resolve().parents[1]
# Exercise the real CLI dispatch for negative runtime cases, but prevent a
# regression from starting a builder or launching a VM.
NO_RUNTIME = """
import sys
from palimpsest_local import cli

def forbidden(*args, **kwargs):
    raise AssertionError('unexpected build or run dispatch')

cli.build_with_buildkit = forbidden
cli.runtime_dispatch.run = forbidden
cli.runtime_dispatch.run_local_oci = forbidden
raise SystemExit(cli.main(sys.argv[1:]))
"""


def archive_with_both_roots(amd: bytes, arm: bytes) -> bytes:
    members = {}
    roots = []
    for payload in (amd, arm):
        with tarfile.open(fileobj=io.BytesIO(payload)) as archive:
            for member in archive.getmembers():
                if member.isfile():
                    value = archive.extractfile(member).read()
                    if member.name == "index.json":
                        roots.extend(json.loads(value)["manifests"])
                    else:
                        if member.name in members:
                            assert members[member.name] == value
                        members[member.name] = value
    members["index.json"] = encoded(
        {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": roots}
    )
    return tar_bytes(members.items())


def identity_server(directory: SyntheticKeystone) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self, status, body, subject=None):
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            if subject:
                self.send_header("X-Subject-Token", subject)
            self.end_headers()
            self.wfile.write(payload)

        def do_POST(self):
            assert urlsplit(self.path).path == "/v3/auth/tokens"
            self.respond(*directory.authenticate(json.loads(self.rfile.read(int(self.headers["Content-Length"])))))

        def do_GET(self):
            parsed = urlsplit(self.path)
            self.respond(
                *directory.get(
                    parsed.path,
                    parse_qs(parsed.query, keep_blank_values=True),
                    self.headers.get("X-Auth-Token"),
                    self.headers.get("X-Subject-Token"),
                )
            )

    return ThreadingHTTPServer(("127.0.0.1", 0), Handler)


async def smoke(root: Path, real: Path, cli_path: Path) -> None:
    amd_bytes = real.read_bytes()
    assert digest(amd_bytes) == ARCHIVE, "not the original M53-02 amd64 archive"
    directory = SyntheticKeystone(
        {
            "validator": {
                "id": READER,
                "name": "synthetic-reader",
                "password": "synthetic-only",
                "domain_id": "default",
            },
            "roles": [{"id": "role-" + name, "name": name} for name in ROLE_NAMES],
            "edges": ROLE_EDGES,
            "users": [{"id": OWNER, "name": "matrix-owner", "label": "matrix", "enabled": True}],
            "projects": [{"id": PROJECT, "name": "m53-qa", "enabled": True}],
            "assignments": [
                {"user": OWNER, "project": PROJECT, "role": "manager"},
                {"user": READER, "system": True, "role": "reader"},
            ],
        }
    )
    subject = directory.mint(OWNER, PROJECT)
    with identity_server(directory) as identity, socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host = f"127.0.0.1:{listener.getsockname()[1]}"
        origin = "https://" + host
        db_url = f"sqlite+aiosqlite:///{root / 'hub.sqlite'}"
        os.environ.update(
            {
                "DATABASE_URL": db_url,
                "REDIS_URL": "redis://127.0.0.1:1/0",
                "PALIMPSEST_HUB_LOCAL_PATH": str(root / "cas"),
                "PALIMPSEST_HUB_PACKAGE_PUBLIC_ORIGIN": origin,
                "PALIMPSEST_HUB_PACKAGE_FORBIDDEN_PROJECT_IDS": json.dumps(["e" * 32]),
                "PALIMPSEST_HUB_PACKAGE_FORBIDDEN_USER_IDS": json.dumps(["d" * 32]),
                "OS_AUTH_URL": f"http://127.0.0.1:{identity.server_port}/v3",
                "OS_USERNAME": "unused",
                "OS_PASSWORD": "synthetic-unused",
                "OS_PROJECT_NAME": "unused",
                "OS_USER_DOMAIN_NAME": "Default",
                "OS_PROJECT_DOMAIN_NAME": "Default",
                "OS_READER_USERNAME": "synthetic-reader",
                "OS_READER_PASSWORD": "synthetic-only",
            }
        )
        from palimpsest_hub.main import app
        from palimpsest_hub.models import Base

        engine = create_async_engine(db_url)
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
        finally:
            await engine.dispose()
        key_file, cert = root / "tls-key.pem", root / "tls-cert.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=127.0.0.1",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(key_file),
                "-out",
                str(cert),
            ],
            check=True,
            capture_output=True,
            timeout=10,
        )
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                lifespan="on",
                access_log=False,
                ssl_keyfile=str(key_file),
                ssl_certfile=str(cert),
                log_level="warning",
            )
        )
        worker = threading.Thread(target=identity.serve_forever, daemon=True)
        worker.start()
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("Hub exited before readiness")
                    await asyncio.sleep(0.01)
            trust = ssl.create_default_context(cafile=str(cert))
            async with httpx.AsyncClient(base_url=origin, verify=trust, trust_env=False, timeout=5) as session:
                await matrix(session, root, cert, host, subject, cli_path, real, amd_bytes)
        finally:
            server.should_exit = True
            try:
                await asyncio.wait_for(serving, timeout=5)
            finally:
                await asyncio.to_thread(identity.shutdown)
                await asyncio.to_thread(worker.join, 2)


async def matrix(http, root, cert, host, subject, cli_path, real, amd_bytes):
    arm_bytes, arm_body, _ = image_archive(b"fixture only, no executable", architecture="arm64", claimed_arch="arm64")
    lied_bytes, lied_body, _ = image_archive(b"fixture only, no executable", architecture="arm64", claimed_arch="amd64")
    arm_digest = arm_body["root_digest"]
    assert arm_digest == lied_body["root_digest"] != AMD
    arm, lied, multi = (root / name for name in ("arm64.oci.tar", "arm-claimed-amd64.oci.tar", "two-roots.oci.tar"))
    arm.write_bytes(arm_bytes)
    lied.write_bytes(lied_bytes)
    multi.write_bytes(archive_with_both_roots(amd_bytes, arm_bytes))

    async def request(method, path, status, **kwargs):
        response = await http.request(method, path, **kwargs)
        print(f"{method} {response.request.url.raw_path.decode()}: {response.status_code}", flush=True)
        assert response.status_code == status, (path, response.status_code)
        return response

    await request("GET", "/health", 200)
    original = {"X-Auth-Token": subject, "X-Project-Id": PROJECT}
    registered = await request("PUT", f"/v1/projects/{PROJECT}/namespace", 201, headers=original, json={})
    namespace = registered.json()["namespace"]
    api = f"/v1/projects/{namespace}"
    issued = await request(
        "POST",
        f"{api}/keys",
        201,
        headers=original,
        json={
            "name": "m53-loopback",
            "scope": {"packages": ["amd64-compile"]},
            "actions": ["packages:read", "packages:write"],
            "expires_in_days": 1,
        },
    )
    secret = issued.json()["secret"]
    bearer = {"Authorization": "Bearer " + secret}
    project_pkg = f"{host}/{namespace}/amd64-compile"
    tag = project_pkg + ":example"
    pkg = {"package": "amd64-compile"}
    env = {**os.environ, "PYTHONPATH": str(WORKTREE / "src"), "PALIMPSEST_PACKAGE_KEY": secret}

    async def cli(*args, expected=0, contains=None):
        command = list(map(str, args))
        guarded = command[0] in {"run", "build"}
        argv = [sys.executable, "-c", NO_RUNTIME, *command] if guarded else [str(cli_path), *command]
        proc = await asyncio.to_thread(
            subprocess.run, argv, cwd=WORKTREE, env=env, text=True, capture_output=True, timeout=12
        )
        guard = " (runtime dispatch blocked)" if guarded else ""
        print(f"$ {shlex.join([str(cli_path), *command])}  # rc={proc.returncode}{guard}", flush=True)
        assert proc.returncode == expected, proc.stderr
        if proc.stderr.strip():
            print(proc.stderr.strip(), flush=True)
        if contains:
            assert contains in proc.stderr, proc.stderr
        return proc.stdout

    async def resolution(expected, arch):
        response = await request("GET", f"{api}/resolve", 200, params={**pkg, "tag": "example"}, headers=bearer)
        metadata = response.json()
        assert metadata["digest"] == expected and response.headers["etag"] == f'"{expected}"'
        assert metadata["platforms"] == [{"os": "linux", "architecture": arch}]
        print(f"  {expected} -> linux/{arch}", flush=True)

    async def publish(tag_ref, archive, manifest, arch):
        result = json.loads(await cli("push", tag_ref, "--input", archive, "--manifest", manifest))
        assert result["digest"] == manifest and result["platforms"] == [{"os": "linux", "architecture": arch}]
        assert result["upload_archive_digest"] == digest(archive.read_bytes())
        print(f"  {manifest} -> linux/{arch}; {result['upload_archive_digest']}", flush=True)

    async def pull(ref, file, manifest, payload):
        result = json.loads(await cli("pull", ref, "--output", file))
        assert result["digest"] == manifest and result["reference"] == project_pkg + "@" + manifest
        assert file.read_bytes() == payload
        print(f"  byte equality yes; {len(payload)} bytes; {digest(payload)}", flush=True)

    await cli(
        "registry",
        "add",
        "m53",
        host,
        "--protocol",
        "palimpsest",
        "--api-base",
        "https://" + host + "/v1",
        "--namespace",
        namespace,
        "--ca",
        cert,
    )
    await publish(tag, real, AMD, "amd64")
    await resolution(AMD, "amd64")
    await pull(tag, root / "amd64-by-tag.oci.tar", AMD, amd_bytes)
    await cli(
        "push", tag, "--input", arm, "--manifest", AMD, expected=1, contains="selected package root is not declared"
    )
    await cli(
        "push",
        tag,
        "--input",
        lied,
        "--manifest",
        arm_digest,
        expected=1,
        contains="platform disagrees with image config",
    )
    await cli(
        "push",
        tag,
        "--input",
        arm,
        "--manifest",
        arm_digest,
        "--platform",
        "linux/amd64",
        expected=1,
        contains="--platform is unsupported",
    )
    staged = await request(
        "POST",
        f"{api}/uploads",
        201,
        params=pkg,
        headers=bearer,
        json={**lied_body, "tag": "example", "expected_tag_digest": AMD},
    )
    upload = f"{api}/uploads/{staged.json()['upload_id']}"
    await request(
        "PATCH",
        upload,
        204,
        params=pkg,
        content=lied_bytes,
        headers={**bearer, "Content-Type": "application/octet-stream", "Upload-Offset": "0"},
    )
    denied = await request("PUT", upload, 422, params=pkg, headers=bearer, json={})
    assert denied.json()["error"]["code"] == "CONTENT_INVALID"
    print("  CONTENT_INVALID", flush=True)
    await resolution(AMD, "amd64")
    await publish(project_pkg + ":arm64-fixture", arm, arm_digest, "arm64")
    await resolution(AMD, "amd64")
    await publish(tag, arm, arm_digest, "arm64")
    await resolution(arm_digest, "arm64")
    moved, pinned = root / "arm64-by-tag.oci.tar", root / "amd64-by-pin.oci.tar"
    await pull(tag, moved, arm_digest, arm_bytes)
    await pull(project_pkg + "@" + AMD, pinned, AMD, amd_bytes)
    missing = root / "wrong-platform.oci.tar"
    await cli(
        "pull", tag, "--output", missing, "--platform", "linux/amd64", expected=1, contains="--platform is unsupported"
    )
    assert not missing.exists()
    for path, digest_value, wrong in ((pinned, AMD, "linux/arm64"), (moved, arm_digest, "linux/amd64")):
        try:
            LocalArchiveSource(path, digest_value).snapshot_acquisition(
                None, SourceCAS(root / "source-cas"), platform=wrong
            )
        except ArtifactValidationError as exc:
            assert str(exc) == f"OCI layout root platform must target exactly {wrong}", str(exc)
            print(
                f"LocalArchiveSource({path.name}, {digest_value}).snapshot_acquisition(platform={wrong}): {exc}",
                flush=True,
            )
        else:
            raise AssertionError("cross-platform OCI selection was accepted")
    await publish(project_pkg + ":two-roots", multi, AMD, "amd64")
    await cli(
        "run",
        project_pkg + ":two-roots",
        "--name",
        "m53-pin",
        "--manifest",
        arm_digest,
        expected=1,
        contains="--manifest cannot override the root of a native package reference",
    )
    base = root / "arm64-base.raw"
    base.write_bytes(b"fixture only, not a bootable disk")
    base_digest = digest(base.read_bytes())
    await cli("image", "import", base, "--disk-format", "raw", "--arch", "aarch64")
    output = root / "not-built.oci.tar"
    await cli(
        "build",
        "examples/amd64-compile",
        "--frontend",
        "dockerfile",
        "--offline",
        "--network",
        "none",
        "--platform",
        "linux/amd64",
        "--tag",
        "m53-refusal",
        "--runtime-base",
        base_digest,
        "--runtime-tag",
        "m53-refusal-runtime",
        "--output",
        output,
        expected=1,
        contains=f"--platform linux/amd64 targets x86_64, but --runtime-base {base_digest} is aarch64",
    )
    assert not output.exists()
    local = ContentStore(root / "state/palimpsest/store")
    layer_bytes = b"hsqs-test-fixture-no-filesystem"
    layer_digest = digest(layer_bytes)
    local.write_stream([layer_bytes], expected_digest=layer_digest)
    local.write_metadata(
        layer_digest,
        {
            "kind": "squashfs",
            "media_type": MEDIA_TYPE_LAYER_SQUASHFS,
            "base_image_digest": base_digest,
            "arch": "x86_64",
        },
    )
    await cli(
        "run",
        base_digest,
        "--name",
        "m53-arch-refusal",
        "--layer",
        layer_digest,
        expected=1,
        contains="architecture differs from base image",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="original M53-02 amd64 OCI tar")
    parser.add_argument("--cli", type=Path, required=True, help="installed Palimpsest CLI executable")
    args = parser.parse_args()
    if not __debug__:
        parser.error("run without Python optimization so evidence assertions are active")
    real, cli = args.archive.resolve(strict=True), args.cli.resolve(strict=True)
    path = os.environ.get("PATH", os.defpath)
    os.environ.clear()
    os.environ.update(PATH=path, PYTHONDONTWRITEBYTECODE="1")
    os.umask(0o077)
    with tempfile.TemporaryDirectory(prefix="m53-publish-") as name:
        scratch = Path(name).resolve()
        os.environ.update(
            HOME=str(scratch),
            XDG_CONFIG_HOME=str(scratch / "config"),
            XDG_STATE_HOME=str(scratch / "state"),
            XDG_CACHE_HOME=str(scratch / "cache"),
            XDG_DATA_HOME=str(scratch / "data"),
            PALIMPSEST_LOG_HOME=str(scratch / "logs"),
            DOCKER_CONFIG=str(scratch / "docker"),
            TMPDIR=str(scratch),
        )
        asyncio.run(smoke(scratch, real, cli))
    print("M53-03 matrix PASS, scratch removed", flush=True)


if __name__ == "__main__":
    main()
