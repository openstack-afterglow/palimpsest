"""Inventory-bound ordinary Hub drain observations, independent of native bootstrap."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import socket
import subprocess
import time
from pathlib import Path

from palimpsest_local.native_material import private_bytes

from palimpsest_hub.services.native_state_connection import NativeStateError

_INVENTORY = "palimpsest.ordinary-copy-inventory.v1"
_OBSERVATION = "palimpsest.ordinary-copy-drain-observation.v1"
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
_ISOLATED = "isolated-bootstrap-destination"


def sql_endpoint(host, port) -> tuple[str, int]:
    if (
        not isinstance(host, str)
        or not host.isascii()
        or "%" in host
        or type(port) is not int
        or not 1 <= port <= 65535
    ):
        raise _invalid()
    try:
        return ipaddress.ip_address(host).compressed, port
    except ValueError:
        canonical = host.lower()
        if len(canonical) > 253 or not all(
            _DNS_LABEL.fullmatch(part) for part in canonical.removesuffix(".").split(".")
        ):
            raise _invalid() from None
        return canonical, port


def _invalid() -> NativeStateError:
    return NativeStateError("ordinary copy requires fresh stopped-writer proof for the exact reviewed inventory")


def _pairs(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _load(path: Path, expected: str | None = None):
    raw = private_bytes(path, maximum=65536)
    actual = hashlib.sha256(raw).hexdigest()
    if expected is not None and expected != actual:
        raise _invalid()
    return json.loads(raw, object_pairs_hook=_pairs), actual


def _names(values) -> bool:
    return (
        isinstance(values, list)
        and len(values) <= 64
        and all(isinstance(name, str) and _NAME.fullmatch(name) is not None for name in values)
        and values == sorted(set(values))
    )


def _review(args):
    inventory, inventory_digest = _load(args.inventory_file, args.inventory_sha256)
    barrier, barrier_digest = _load(args.barrier_file, args.barrier_sha256)
    now = int(time.time())
    if (
        not isinstance(inventory, dict)
        or inventory.keys()
        not in (
            {"schema", "ordinary_database", "ordinary_user", "controllers", "sql_endpoint"},
            {"schema", "ordinary_database", "ordinary_user", "controllers", "sql_endpoint", "mode"},
        )
        or inventory["schema"] != _INVENTORY
        or (inventory["ordinary_database"], inventory["ordinary_user"]) != (args.ordinary_database, args.ordinary_user)
        or not isinstance(inventory["controllers"], dict)
        or len(inventory["controllers"]) > 32
        or not all(_NAME.fullmatch(host) for host in inventory["controllers"])
        or not isinstance(barrier, dict)
        or barrier.get("inventory_sha256") != inventory_digest
        or barrier.get("controllers") != sorted(inventory["controllers"])
        or barrier.get("legacy_writers_excluded") is not True
        or barrier.get("maintenance_barrier") is not True
        or barrier.get("native_disabled") is not True
        or type(barrier.get("expires_at")) is not int
        or barrier["expires_at"] <= now
    ):
        raise _invalid()
    endpoint = inventory["sql_endpoint"]
    if not isinstance(endpoint, dict) or endpoint.keys() != {"host", "port"}:
        raise _invalid()
    address = sql_endpoint(endpoint["host"], endpoint["port"])
    isolated = inventory.get("mode") == _ISOLATED
    if isolated:
        if (
            inventory["controllers"]
            or barrier.get("isolated_destination") is not True
            or barrier.get("bootstrap_complete") is not True
            or barrier.get("no_deployed_writers") is not True
        ):
            raise _invalid()
    elif "mode" in inventory or not inventory["controllers"]:
        raise _invalid()
    for writer in inventory["controllers"].values():
        if (
            not isinstance(writer, dict)
            or writer.keys() != {"systemd", "docker"}
            or not _names(writer["systemd"])
            or not _names(writer["docker"])
            or not (writer["systemd"] or writer["docker"])
            or not all(name.endswith(".service") for name in writer["systemd"])
        ):
            raise _invalid()
    return inventory["controllers"], inventory_digest, barrier_digest, barrier["expires_at"], address, isolated


def _command(*args: str) -> str:
    return subprocess.run(
        args,
        text=True,
        capture_output=True,
        check=True,
        timeout=10,
        env={"PATH": "/usr/local/bin:/usr/bin:/bin", "LC_ALL": "C"},
    ).stdout.strip()


def _assert_stopped(writer: dict) -> None:
    for name in writer["systemd"]:
        result = _command(
            "systemctl",
            "--system",
            "show",
            "--all",
            "--property=Id,LoadState,ActiveState,SubState,MainPID,ControlPID,Job",
            "--",
            name,
        )
        state = _pairs([tuple(line.split("=", 1)) for line in result.splitlines()])
        if (
            state.get("Id") != name
            or state.get("LoadState") not in {"loaded", "masked"}
            or (state.get("ActiveState"), state.get("SubState")) != ("inactive", "dead")
            or (state.get("MainPID"), state.get("ControlPID")) != ("0", "0")
            or state.get("Job") not in {"", "0"}
        ):
            raise _invalid()
    for name in writer["docker"]:
        result = _command(
            "docker",
            "--host=unix:///var/run/docker.sock",
            "container",
            "inspect",
            "--format={{json .Name}} {{json .State.Status}}",
            "--",
            name,
        )
        details = result.split()
        if (
            len(details) != 2
            or json.loads(details[0]) != "/" + name
            or json.loads(details[1]) not in {"created", "exited", "dead"}
        ):
            raise _invalid()


def observe_copy_drain(args) -> dict:
    """Inspect the reviewed writer selectors on this local controller, without stopping anything."""
    try:
        controllers, inventory, barrier, expires, _, isolated = _review(args)
        if isolated:
            raise _invalid()
        host = socket.gethostname()
        started = int(time.time())
        _assert_stopped(controllers[host])
        if int(time.time()) >= min(expires, started + 300):
            raise _invalid()
        return {
            "schema": _OBSERVATION,
            "controller": host,
            "inventory_sha256": inventory,
            "barrier_sha256": barrier,
            "observed_unix": started,
            "writers_stopped": True,
        }
    except (KeyError, ValueError, TypeError, RecursionError, subprocess.SubprocessError):
        raise _invalid() from None


def require_copy_drain(args) -> tuple[tuple[str, int], bool, int]:
    try:
        controllers, inventory, barrier, expires, endpoint, isolated = _review(args)
        observations, _ = _load(args.probe_file)
        if not isinstance(observations, list) or len(observations) != len(controllers):
            raise _invalid()
        remaining = set(controllers)
        now = int(time.time())
        for observation in observations:
            if (
                not isinstance(observation, dict)
                or observation.keys()
                != {"schema", "controller", "inventory_sha256", "barrier_sha256", "observed_unix", "writers_stopped"}
                or observation["schema"] != _OBSERVATION
                or observation["controller"] not in remaining
                or observation["inventory_sha256"] != inventory
                or observation["barrier_sha256"] != barrier
                or observation["writers_stopped"] is not True
                or type(observation["observed_unix"]) is not int
                or not 0 <= now - observation["observed_unix"] < 300
                or now >= expires
            ):
                raise _invalid()
            remaining.remove(observation["controller"])
            expires = min(expires, observation["observed_unix"] + 300)
        return endpoint, isolated, expires
    except (KeyError, ValueError, TypeError, RecursionError):
        raise _invalid() from None
