"""Conservative, anonymous OCI size estimation (no layer downloads)."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time

import urllib3

DEFAULT_THRESHOLD = 1024**3
MAX_METADATA = 1024**2
BUDGET = 2.0
CAPACITY_HEADER = "X-Palimpsest-Worker-Capacity"


def stored_class(payload):
    return "small" if (payload or {}).get("build_size_class") == "small" else "large"


def external_bases(dockerfile, platform):
    from palimpsest_local.buildkit import _FROM_RE, _logical_dockerfile_text_lines

    stages, bases = set(), set()
    found = False
    for line in _logical_dockerfile_text_lines(dockerfile):
        if line.startswith("#") or "<<" in line:
            raise ValueError("ambiguous Dockerfile parser semantics")
        if line.split()[0].lower() != "from":
            continue
        match = _FROM_RE.fullmatch(line)
        if match is None:
            raise ValueError("invalid FROM")
        source, stage = match.groups()
        options = line.split()[1:]
        while options and options[0].startswith("--"):
            if options.pop(0) != f"--platform={platform}":
                raise ValueError("unknown FROM option or platform")
        if "$" in source:
            raise ValueError("dynamic FROM")
        found = True
        if source.lower() != "scratch" and source.lower() not in stages:
            bases.add(source)
        if stage:
            if stage.lower() in stages:
                raise ValueError("duplicate build stage")
            stages.add(stage.lower())
    if not found or len(bases) > 8:
        raise ValueError("no FROM or too many base images")
    return sorted(bases)


def _document(pool, url, deadline, *, expected=None, accept="application/json"):
    from palimpsest_local.oci_image import strict_json_object

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    response = pool.request(
        "GET",
        url,
        headers={"Accept": accept, "Accept-Encoding": "identity"},
        timeout=urllib3.Timeout(total=remaining, connect=min(remaining, 0.75), read=min(remaining, 0.75)),
        redirect=False,
        retries=False,
        preload_content=False,
        decode_content=False,
    )
    try:
        if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("unavailable registry metadata")
        data = bytearray()
        for chunk in response.stream(16 * 1024, decode_content=False):
            data.extend(chunk)
            if len(data) > MAX_METADATA or time.monotonic() >= deadline:
                raise ValueError("registry metadata exceeds budget")
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if digest != response.headers.get("Docker-Content-Digest", digest) or (expected and digest != expected):
            raise ValueError("registry metadata digest mismatch")
        return strict_json_object(bytes(data), "registry metadata")
    finally:
        response.close()
        response.release_conn()


def _layer_bytes(pool, ref, hosts, platform, deadline):
    from palimpsest_local.docker_hub import _ACCEPT, _CONFIG_TYPES, _IMAGE_TYPES, _INDEX_TYPES
    from palimpsest_local.oci_provenance import Descriptor

    host = "registry-1.docker.io" if ref.endpoint == "docker.io" else ref.endpoint
    if host not in hosts:
        raise ValueError("registry transport host not allowed")
    base = f"https://{host}/v2/{ref.repository}"
    os_name, arch = platform.split("/")
    doc = _document(pool, f"{base}/manifests/{ref.digest or ref.tag}", deadline, expected=ref.digest, accept=_ACCEPT)
    indexed = doc.get("mediaType") in _INDEX_TYPES
    if indexed:
        if doc.get("schemaVersion") != 2:
            raise ValueError("invalid registry index")
        candidates = [
            item
            for item in doc["manifests"]
            if item.get("platform", {}).get("os") == os_name and item.get("platform", {}).get("architecture") == arch
        ]
        if len(candidates) != 1:
            raise ValueError("ambiguous platform")
        child = Descriptor.from_dict({key: candidates[0][key] for key in ("mediaType", "digest", "size")})
        if child.media_type not in _IMAGE_TYPES:
            raise ValueError("unsupported child manifest")
        doc = _document(pool, f"{base}/manifests/{child.digest}", deadline, expected=child.digest, accept=_ACCEPT)
    if doc.get("schemaVersion") != 2 or doc.get("mediaType") not in _IMAGE_TYPES:
        raise ValueError("invalid image manifest")
    config = Descriptor.from_dict(doc["config"])
    if config.media_type not in _CONFIG_TYPES:
        raise ValueError("invalid image config descriptor")
    if not indexed:
        config_doc = _document(pool, f"{base}/blobs/{config.digest}", deadline, expected=config.digest)
        if (config_doc.get("os"), config_doc.get("architecture")) != (os_name, arch):
            raise ValueError("wrong image platform")
    if not isinstance(doc["layers"], list):
        raise ValueError("invalid layer list")
    return sum(Descriptor.from_dict(item).size for item in doc["layers"])


def _estimate(kind, payload, settings, policy, normalize, deadline):
    from palimpsest_local.registry import default_registry_config, resolve_image_reference

    hosts = settings.palimpsest_hub_registry_hosts
    platform = payload["platform"]
    bases = [payload["reference"]] if kind == "registry" else external_bases(payload["dockerfile"], platform)
    refs = []
    for base in bases:
        canonical = normalize(base, hosts)
        ref = resolve_image_reference(canonical, default_registry_config(), environment={})
        policy.admit(ref)
        refs.append(ref)
    threshold = settings.palimpsest_hub_build_large_threshold_bytes
    pool = urllib3.PoolManager(ssl_minimum_version="TLSv1.2")
    try:
        total = 0
        for ref in {ref.canonical: ref for ref in refs}.values():
            total += _layer_bytes(pool, ref, hosts, platform, deadline)
            if total >= threshold:
                return "large"
        return "small"
    finally:
        pool.clear()


async def classify(kind, payload, settings, policy, normalize):
    requested = payload.get("build_size", "auto")
    if requested in ("small", "large"):
        return requested
    try:
        async with asyncio.timeout(BUDGET):
            return await asyncio.to_thread(
                _estimate, kind, payload, settings, policy, normalize, time.monotonic() + BUDGET
            )
    except Exception as exc:
        # Never expose caller input, registry responses, or network exceptions.
        logging.getLogger(__name__).debug("Image size estimate unavailable: %s", type(exc).__name__)
        return "large"
