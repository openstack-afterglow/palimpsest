"""Build size classes: which queued image jobs a small build worker may take.

A class is scheduling advice and lives in its own table, never in the job's request JSON: every Hub version
hashes that JSON, so a Hub that does not know this table still accepts the job. A job without a row was never
measured and counts as large.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
from contextlib import suppress
from pathlib import Path

from palimpsest_hub.services import registry_size

CAPACITY_HEADER = "X-Palimpsest-Worker-Capacity"
LOOKUPS = 2  # Registry lookups running at once in this process; further ones are not queued.
LOOKUP_SECONDS = 3.0  # The lookup process ends itself after this time, whatever it is waiting for.
KILL_SECONDS = 0.5  # The Hub kills it this much later if it has not: no lookup outlives the sum.
MAX_IMAGES = 8
_active = 0


def effective(requested, measured):
    """The scheduled class: small only if it was measured so; a caller can only ask for more."""
    return "small" if measured == "small" and requested != "large" else "large"


def image_references(dockerfile, platform, run_network):
    """The registry images that bound a Dockerfile's input, or None if anything else can add unmeasured data.

    That includes RUN where the operator gives it a network. Two things stay unbounded and need the caller's
    `large`: what an offline RUN generates or unpacks from the measured input, and the ONBUILD instructions that
    a base image brings along, which are in its config and not in this text.
    """
    from palimpsest_local.buildkit import (
        _FROM_RE,
        _copy_from_sources,
        _instruction_leading_options,
        _is_instruction,
        _logical_dockerfile_text_lines,
    )
    from palimpsest_local.errors import ArtifactValidationError

    stages, images, count = set(), set(), 0
    for line in _logical_dockerfile_text_lines(dockerfile):
        if line.startswith("#"):
            # The fixed built-in frontend ignores `# syntax=`; `# escape=` changes how lines are read.
            if re.match(r"#\s*escape", line, re.IGNORECASE):
                return None
            continue
        if "<<" in line:
            return None
        word = line.split()[0].upper()
        if word == "FROM":
            match = _FROM_RE.fullmatch(line)
            if match is None or re.search(r"[$\\'\"]", line):
                return None
            source, stage = match[1].lower(), (match[2] or "").lower()
            options = [item for item in line.split()[1:] if item.startswith("--")]
            if any(item != f"--platform={platform}" for item in options) or stage in stages:
                return None
            if source != "scratch" and source not in stages:
                images.add(match[1])
            stages.update({stage} - {""})
            count += 1
        elif word == "ONBUILD":
            return None
        elif word in ("COPY", "ADD", "RUN"):
            if not _is_instruction(line, word):
                return None
            try:
                options = _instruction_leading_options(line, word)
                sources = () if word == "RUN" else _copy_from_sources(line)
            except ArtifactValidationError:
                return None
            if word == "RUN" and (
                any(item.lower().startswith("--mount") for item in options)
                or (run_network != "none" and "--network=none" not in options)
            ):
                return None
            # URLs, Git remotes in every accepted spelling, and text that could expand or unquote to one.
            if word == "ADD" and re.search(r"://|@|github\.com/|[$\\'\"]", line, re.IGNORECASE):
                return None
            for source in sources:
                if source.lower() not in stages and not (source.isdecimal() and int(source) < count - 1):
                    return None
    return sorted(images) if count and len(images) <= MAX_IMAGES else None


async def classify(kind, payload, context_bytes, settings, normalize):
    """`small`, `large`, `unmeasured` (its size cannot be known) or `unknown` (the lookup failed; try again)."""
    from palimpsest_local.registry import default_registry_config, resolve_image_reference

    references = (
        [payload["reference"]]
        if kind == "registry"
        else image_references(payload["dockerfile"], payload["platform"], settings.palimpsest_hub_image_run_network)
    )
    if references is None:
        return "unmeasured"
    threshold = settings.palimpsest_hub_build_large_threshold_bytes
    if context_bytes >= threshold:
        return "large"
    hosts, images = settings.palimpsest_hub_registry_hosts, set()
    for reference in references:
        ref = resolve_image_reference(normalize(reference, hosts), default_registry_config(), environment={})
        host = "registry-1.docker.io" if ref.endpoint == "docker.io" else ref.endpoint
        if host not in hosts:
            return "unmeasured"
        images.add((host, ref.repository, ref.digest or ref.tag))
    if not images:
        return "small"
    size = await _lookup(
        {"images": sorted(images), "platform": payload["platform"], "enough": threshold - context_bytes}
    )
    if size is None:
        return "unknown"
    return "large" if context_bytes + size >= threshold else "small"


async def _lookup(request):
    global _active
    if _active >= LOOKUPS:
        return None
    _active += 1
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            str(Path(registry_size.__file__)),
            str(LOOKUP_SECONDS),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            # The Hub's environment holds its credentials.
            env={key: os.environ[key] for key in ("SSL_CERT_FILE", "SSL_CERT_DIR") if key in os.environ},
        )
        async with asyncio.timeout(LOOKUP_SECONDS + KILL_SECONDS):
            output, _ = await process.communicate(json.dumps(request).encode())
        return int(output) if process.returncode == 0 else None
    except (OSError, ValueError, TimeoutError) as exc:
        logging.getLogger(__name__).debug("Image size lookup failed: %s", type(exc).__name__)
        return None
    finally:
        try:
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
        finally:
            _active -= 1
