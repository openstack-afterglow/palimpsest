"""Offline tests for c6_static using synthetic OCI archives (no network, no VM)."""

import gzip
import hashlib
import io
import json
import struct
import sys
import tarfile
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import c6_static  # noqa: E402


def elf(needed=(), interp=None, machine=62, runpath=None):
    """Minimal ELF64 LE: one PT_LOAD covering the file, optional PT_INTERP and PT_DYNAMIC."""
    strtab = b"\0"
    offsets = {}
    for name in [*needed, *([runpath] if runpath else [])]:
        offsets[name] = len(strtab)
        strtab += name.encode() + b"\0"
    interp_bytes = (interp.encode() + b"\0") if interp else b""
    dyn = [(c6_static.DT_NEEDED, offsets[n]) for n in needed]
    if runpath:
        dyn.append((c6_static.DT_RUNPATH, offsets[runpath]))
    phnum = 1 + (1 if interp else 0) + 1
    head = 64 + 56 * phnum
    interp_off = head
    str_off = interp_off + len(interp_bytes)
    dyn_off = str_off + len(strtab)
    dyn.append((c6_static.DT_STRTAB, str_off))
    dyn.append((0, 0))
    dyn_bytes = b"".join(struct.pack("<qQ", t, v) for t, v in dyn)
    total = dyn_off + len(dyn_bytes)
    header = bytearray(64)
    header[:4] = b"\x7fELF"
    header[4], header[5], header[6] = 2, 1, 1
    struct.pack_into("<H", header, 18, machine)
    struct.pack_into("<Q", header, 32, 64)
    struct.pack_into("<HH", header, 54, 56, phnum)
    phs = struct.pack("<IIQQQQQQ", c6_static.PT_LOAD, 5, 0, 0, 0, total, total, 0x1000)
    if interp:
        phs += struct.pack("<IIQQQQQQ", c6_static.PT_INTERP, 4, interp_off, interp_off, 0, len(interp_bytes), len(interp_bytes), 1)
    phs += struct.pack("<IIQQQQQQ", c6_static.PT_DYNAMIC, 6, dyn_off, dyn_off, 0, len(dyn_bytes), len(dyn_bytes), 8)
    return bytes(header) + phs + interp_bytes + strtab + dyn_bytes


def layer(files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, payload in files:
            info = tarfile.TarInfo(name)
            if payload is None:
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif isinstance(payload, tuple):
                info.type = tarfile.SYMTYPE
                info.linkname = payload[0]
                tar.addfile(info)
            else:
                info.size = len(payload)
                tar.addfile(info, io.BytesIO(payload))
    return gzip.compress(buf.getvalue(), mtime=0)


def archive(directory, layers, process, env=None, arch="amd64"):
    blobs, descs = {}, []
    for data in layers:
        digest = hashlib.sha256(data).hexdigest()
        blobs[digest] = data
        descs.append({"mediaType": "application/vnd.oci.image.layer.v1.tar+gzip", "digest": "sha256:" + digest, "size": len(data)})
    config = json.dumps({"architecture": arch, "os": "linux", "config": {"Entrypoint": process, "Env": env or []}}).encode()
    chex = hashlib.sha256(config).hexdigest()
    blobs[chex] = config
    manifest = json.dumps(
        {"schemaVersion": 2, "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": "sha256:" + chex, "size": len(config)}, "layers": descs}
    ).encode()
    mhex = hashlib.sha256(manifest).hexdigest()
    blobs[mhex] = manifest
    path = Path(directory) / "t.oci.tar"
    with tarfile.open(path, "w") as tar:
        def add(name, data):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        add("index.json", json.dumps({"manifests": [{"digest": "sha256:" + mhex}]}).encode())
        for digest, data in blobs.items():
            add("blobs/sha256/" + digest, data)
    return path


def run(layers, process, **kw):
    with tempfile.TemporaryDirectory() as d:
        return c6_static.analyze_archive(archive(d, layers, process, **kw))


def test_resolved_through_symlinked_libdir_and_runpath():
    base = layer([("lib64/", None), ("usr/", None), ("usr/lib/", None), ("lib", ("usr/lib",)),
                  ("usr/lib/libc.so.6", elf()), ("usr/lib/libz.so.1", elf(needed=["libc.so.6"])),
                  ("usr/lib/ld.so", elf()), ("bin/", None),
                  ("bin/app", elf(needed=["libz.so.1", "libc.so.6"], interp="/lib/ld.so"))])
    result = run([base], ["/bin/app"])
    assert result["status"] == "deps_resolved" and result["needed_total"] == 2 and result["interp"] == "/lib/ld.so"


def test_whiteout_in_later_layer_makes_dependency_unresolved():
    base = layer([("usr/", None), ("usr/lib/", None), ("lib/", None), ("bin/", None), ("usr/lib/libz.so.1", elf()),
                  ("lib/ld.so", elf()), ("bin/app", elf(needed=["libz.so.1"], interp="/lib/ld.so"))])
    top = layer([("usr/lib/.wh.libz.so.1", b"")])
    result = run([base, top], ["/bin/app"])
    assert result["status"] == "deps_unresolved" and result["unresolved"] == ["libz.so.1"]


def test_missing_interpreter_and_wrong_machine_and_missing_exe():
    files = [("bin/", None), ("bin/app", elf(interp="/lib/missing.so")), ("bin/arm", elf(machine=183))]
    assert run([layer(files)], ["/bin/app"])["unresolved"] == ["interp:/lib/missing.so"]
    assert run([layer(files)], ["/bin/arm"])["status"] == "wrong_machine"
    assert run([layer(files)], ["/bin/none"])["status"] == "exe_missing"


def test_shebang_env_resolves_through_path_and_checks_interpreter_deps():
    files = [("bin/", None), ("usr/", None), ("usr/bin/", None), ("lib/", None), ("lib/ld.so", elf()),
             ("usr/bin/tool", b"#!/usr/bin/env sh\necho\n"), ("bin/sh", elf(interp="/lib/ld.so"))]
    result = run([layer(files)], ["/usr/bin/tool"], env=["PATH=/bin"])
    assert result["status"] == "deps_resolved" and result["interpreters"] == ["/bin/sh"]


def test_opaque_whiteout_hides_lower_directory_and_wrong_platform():
    lower = layer([("bin/", None), ("bin/app", elf())])
    upper = layer([("bin/", None), ("bin/.wh..wh..opq", b"")])
    assert run([lower, upper], ["/bin/app"])["status"] == "exe_missing"
    assert run([lower], ["/bin/app"], arch="arm64")["status"] == "wrong_platform"


if __name__ == "__main__":
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
