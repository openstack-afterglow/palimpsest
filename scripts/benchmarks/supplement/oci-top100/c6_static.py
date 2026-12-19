"""Static, execution-free dependency check of an OCI image's default process.

Reads a local oci-archive tar. Classifies whether the image's own root
filesystem can supply the ELF interpreter and DT_NEEDED closure of the default
process. It never runs image code and says nothing about kernel syscall ABI,
glibc symbol versions, or runtime behaviour.
"""

from __future__ import annotations

import gzip
import json
import posixpath
import shutil
import struct
import tarfile
import tempfile
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
LIB_DIRS = (
    "/lib64",
    "/lib/x86_64-linux-gnu",
    "/usr/lib/x86_64-linux-gnu",
    "/usr/lib64",
    "/lib",
    "/usr/lib",
    "/usr/local/lib",
)
MAX_LIBS = 400
MAX_LINKS = 40
EM_X86_64 = 62
PT_LOAD, PT_DYNAMIC, PT_INTERP = 1, 2, 3
DT_NEEDED, DT_STRTAB, DT_RPATH, DT_RUNPATH = 1, 5, 15, 29
LAYER_MEDIA = {
    "application/vnd.oci.image.layer.v1.tar": "tar",
    "application/vnd.oci.image.layer.v1.tar+gzip": "gzip",
    "application/vnd.docker.image.rootfs.diff.tar.gzip": "gzip",
}


class AnalysisError(Exception):
    pass


@dataclass
class Entry:
    kind: str  # file | dir | symlink
    layer: int
    offset: int = 0
    size: int = 0
    link: str = ""


def normalize(path, cwd="/"):
    joined = path if path.startswith("/") else posixpath.join(cwd, path)
    return posixpath.normpath(joined)


class Root:
    """Merged view of OCI layers with whiteouts applied, symlinks resolvable."""

    def __init__(self, layers, entries):
        self.layers = layers  # list of open uncompressed tar file objects
        self.entries = entries

    def resolve(self, path):
        """Return (final_path, Entry) following symlinks, or None."""
        parts = [p for p in normalize(path).split("/") if p]
        done = []
        links = 0
        while parts:
            name = parts.pop(0)
            if name in ("", "."):
                continue
            if name == "..":
                if done:
                    done.pop()
                continue
            cur = "/" + "/".join([*done, name])
            entry = self.entries.get(cur)
            if entry is None:
                return None
            if entry.kind == "symlink":
                links += 1
                if links > MAX_LINKS:
                    return None
                target = entry.link
                if target.startswith("/"):
                    done = []
                parts = [p for p in target.split("/") if p] + parts
                continue
            done.append(name)
        final = "/" + "/".join(done)
        entry = self.entries.get(final) if done else Entry("dir", -1)
        return (final, entry) if entry else None

    def read(self, entry, limit=None):
        fobj = self.layers[entry.layer]
        fobj.seek(entry.offset)
        return fobj.read(entry.size if limit is None else min(entry.size, limit))


def _decompress(blob, media, scratch, index):
    target = scratch / f"layer{index}.tar"
    with blob as source, target.open("wb") as out:
        if media == "gzip":
            with gzip.GzipFile(fileobj=source) as zipped:
                shutil.copyfileobj(zipped, out, 1 << 20)
        else:
            shutil.copyfileobj(source, out, 1 << 20)
    return target


def _index_layer(path, layer, entries):
    with tarfile.open(path, "r:") as tar:
        for member in tar:
            name = normalize("/" + member.name)
            base = posixpath.basename(name)
            parent = posixpath.dirname(name)
            if base == ".wh..wh..opq":
                prefix = parent.rstrip("/") + "/"
                for key in [k for k in entries if k.startswith(prefix)]:
                    del entries[key]
                continue
            if base.startswith(".wh."):
                victim = posixpath.join(parent, base[4:])
                prefix = victim + "/"
                for key in [k for k in entries if k == victim or k.startswith(prefix)]:
                    del entries[key]
                continue
            if member.isdir():
                entries[name] = Entry("dir", layer)
            elif member.issym():
                entries[name] = Entry("symlink", layer, link=member.linkname)
            elif member.islnk():
                target = entries.get(normalize("/" + member.linkname))
                if target is not None:
                    entries[name] = target
            elif member.isreg():
                entries[name] = Entry("file", layer, member.offset_data, member.size)


def load_archive(archive, scratch):
    """Return (config, Root, manifest_digest). Layers are unpacked into scratch."""
    with tarfile.open(archive, "r:") as outer:

        def blob(digest):
            algo, _, hexdigest = digest.partition(":")
            if algo != "sha256" or not hexdigest.isalnum():
                raise AnalysisError("unsupported digest")
            handle = outer.extractfile(f"blobs/sha256/{hexdigest}")
            if handle is None:
                raise AnalysisError("missing blob " + digest)
            return handle

        index = json.load(outer.extractfile("index.json"))
        descriptors = index["manifests"]
        if len(descriptors) != 1:
            raise AnalysisError("expected exactly one selected manifest")
        digest = descriptors[0]["digest"]
        manifest = json.load(blob(digest))
        if "layers" not in manifest:
            raise AnalysisError("selected descriptor is an index, not a platform manifest")
        config = json.load(blob(manifest["config"]["digest"]))
        files, entries = [], {}
        for number, layer in enumerate(manifest["layers"]):
            media = LAYER_MEDIA.get(layer["mediaType"])
            if media is None:
                raise AnalysisError("unsupported layer media " + layer["mediaType"])
            path = _decompress(blob(layer["digest"]), media, scratch, number)
            files.append(path.open("rb"))
            _index_layer(path, number, entries)
        return config, Root(files, entries), digest


def _parse_elf(data):
    if len(data) < 64 or data[:4] != b"\x7fELF":
        return None
    if data[4] != 2 or data[5] != 1:
        return {"unsupported": "not ELF64 little-endian"}
    machine = struct.unpack_from("<H", data, 18)[0]
    phoff, = struct.unpack_from("<Q", data, 32)
    phentsize, phnum = struct.unpack_from("<HH", data, 54)
    loads, interp, dynamic = [], None, None
    for i in range(phnum):
        base = phoff + i * phentsize
        ptype, _flags, off, vaddr, _paddr, filesz, _memsz, _align = struct.unpack_from("<IIQQQQQQ", data, base)
        if ptype == PT_LOAD:
            loads.append((vaddr, off, filesz))
        elif ptype == PT_INTERP:
            interp = data[off : off + filesz].split(b"\0", 1)[0].decode("latin1")
        elif ptype == PT_DYNAMIC:
            dynamic = (off, filesz)
    info = {"machine": machine, "interp": interp, "needed": [], "runpath": []}
    if dynamic is None:
        return info

    def to_offset(vaddr):
        for start, off, size in loads:
            if start <= vaddr < start + size:
                return off + vaddr - start
        raise AnalysisError("dynamic string table outside PT_LOAD")

    needed, paths, strtab = [], [], None
    off, size = dynamic
    for pos in range(off, off + size, 16):
        tag, value = struct.unpack_from("<qQ", data, pos)
        if tag == 0:
            break
        if tag == DT_NEEDED:
            needed.append(value)
        elif tag in (DT_RPATH, DT_RUNPATH):
            paths.append(value)
        elif tag == DT_STRTAB:
            strtab = to_offset(value)
    if strtab is None:
        if needed:
            raise AnalysisError("DT_NEEDED without DT_STRTAB")
        return info

    def string(value):
        start = strtab + value
        return data[start : data.index(b"\0", start)].decode("latin1")

    info["needed"] = [string(v) for v in needed]
    info["runpath"] = [p for v in paths for p in string(v).split(":") if p]
    return info


def _search_dirs(root, env_paths):
    dirs = list(env_paths)
    seen = set()

    def conf(path):
        if path in seen:
            return
        seen.add(path)
        hit = root.resolve(path)
        if not hit or hit[1].kind != "file":
            return
        for line in root.read(hit[1], 1 << 20).decode("latin1").splitlines():
            line = line.split("#", 1)[0].strip()
            if line.startswith("include "):
                pattern = line.split(None, 1)[1]
                folder = posixpath.dirname(pattern)
                prefix = (folder.rstrip("/")) + "/"
                for key in sorted(root.entries):
                    if key.startswith(prefix) and "/" not in key[len(prefix) :] and key.endswith(".conf"):
                        conf(key)
            elif line.startswith("/"):
                dirs.append(line)

    conf("/etc/ld.so.conf")
    return dirs + list(LIB_DIRS)


def _find_lib(root, name, search, origin_dir):
    if "/" in name:
        return root.resolve(name)
    for folder in search:
        hit = root.resolve(posixpath.join(folder.replace("$ORIGIN", origin_dir), name))
        if hit and hit[1].kind == "file":
            return hit
    return None


def _env(config):
    env = {}
    for item in (config.get("config") or {}).get("Env") or []:
        key, _, value = item.partition("=")
        env[key] = value
    return env


def _which(root, name, env, cwd):
    if "/" in name:
        return root.resolve(normalize(name, cwd))
    for folder in env.get("PATH", DEFAULT_PATH).split(":"):
        hit = root.resolve(posixpath.join(folder or ".", name))
        if hit and hit[1].kind == "file":
            return hit
    return None


def analyze_process(config, root):
    spec = config.get("config") or {}
    argv = list(spec.get("Entrypoint") or []) + list(spec.get("Cmd") or [])
    result = {"process": argv}
    if config.get("architecture") not in (None, "amd64") or config.get("os") not in (None, "linux"):
        result["status"] = "wrong_platform"
        return result
    if not argv:
        result["status"] = "process_empty"
        return result
    env = _env(config)
    cwd = spec.get("WorkingDir") or "/"
    hit = _which(root, argv[0], env, cwd)
    if hit is None or hit[1].kind != "file":
        result.update(status="exe_missing", exe=argv[0])
        return result
    result["exe"] = hit[0]
    search_extra = [p for p in env.get("LD_LIBRARY_PATH", "").split(":") if p]
    seen_libs, missing, hops = {}, [], 0
    current = hit
    while True:
        data = root.read(current[1])
        if data[:2] == b"#!":
            hops += 1
            if hops > 3:
                result["status"] = "shebang_chain_too_long"
                return result
            line = data[2:].split(b"\n", 1)[0].decode("latin1").split()
            if not line:
                result["status"] = "shebang_empty"
                return result
            target = line[0]
            if posixpath.basename(target) == "env" and len(line) > 1:
                target = next((tok for tok in line[1:] if not tok.startswith("-")), None)
                nxt = _which(root, target, env, cwd) if target else None
            else:
                nxt = root.resolve(target)
            if nxt is None or nxt[1].kind != "file":
                result.update(status="interpreter_missing", interpreter=target)
                return result
            result.setdefault("interpreters", []).append(nxt[0])
            current = nxt
            continue
        break
    elf = _parse_elf(data)
    if elf is None:
        result["status"] = "not_elf_or_script"
        return result
    if "unsupported" in elf:
        result["status"] = "elf_unsupported"
        result["detail"] = elf["unsupported"]
        return result
    if elf["machine"] != EM_X86_64:
        result.update(status="wrong_machine", machine=elf["machine"])
        return result
    queue = [(current[0], elf)]
    if elf["interp"]:
        interp = root.resolve(elf["interp"])
        result["interp"] = elf["interp"]
        if interp is None or interp[1].kind != "file":
            missing.append("interp:" + elf["interp"])
    search_base = _search_dirs(root, search_extra)
    scanned = 0
    while queue:
        path, info = queue.pop()
        scanned += 1
        for name in info["needed"]:
            if name in seen_libs:
                continue
            lib = _find_lib(root, name, info["runpath"] + search_base, posixpath.dirname(path))
            if lib is None:
                seen_libs[name] = None
                missing.append(name)
                continue
            seen_libs[name] = lib[0]
            if len(seen_libs) > MAX_LIBS:
                raise AnalysisError("dependency closure exceeds limit")
            parsed = _parse_elf(root.read(lib[1]))
            if parsed and "unsupported" not in parsed:
                if parsed["machine"] != EM_X86_64:
                    missing.append(f"{name}:machine{parsed['machine']}")
                else:
                    queue.append((lib[0], parsed))
    result.update(needed_total=len(seen_libs), objects_scanned=scanned, unresolved=sorted(set(missing)))
    result["status"] = "deps_unresolved" if missing else "deps_resolved"
    return result


def analyze_archive(archive):
    with tempfile.TemporaryDirectory(prefix="c6-static-") as folder:
        config, root, manifest = load_archive(Path(archive), Path(folder))
        try:
            outcome = analyze_process(config, root)
        finally:
            for layer in root.layers:
                layer.close()
    outcome["manifest"] = manifest
    return outcome


if __name__ == "__main__":
    import sys

    print(json.dumps(analyze_archive(sys.argv[1]), indent=2))
