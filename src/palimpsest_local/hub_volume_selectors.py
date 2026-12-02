"""Pure wire validation for Hub launch selectors, not local volume custody."""

from __future__ import annotations

import json
from uuid import UUID

from .volume_names import valid_volume_name

VOLUME_POLICY_VERSION = 2
MAX_MOUNTS = 8
MAX_CREATE_GIB = 100
NO_BACKUP = "No backup. Keep your own data copies outside this service."


class VolumeSelectorError(ValueError):
    def __init__(self, message: str, *, code: str = "volume_invalid", status: int = 422):
        super().__init__(message)
        self.code = code
        self.status = status


def unique_members(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise VolumeSelectorError("JSON object members must be distinct")
        result[key] = value
    return result


def parse_selectors(text: str) -> dict:
    try:
        value = json.loads(text, object_pairs_hook=unique_members)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, VolumeSelectorError):
            raise
        raise VolumeSelectorError("Expected a JSON object of volume selectors") from None
    result = normalize_selectors(value)
    check_selector_limits(result)
    return result


def normalize_selectors(value: object) -> dict:
    if not isinstance(value, dict):
        raise VolumeSelectorError("volumes must be an object of explicit selectors")
    result = {}
    for alias, selector in value.items():
        if not valid_volume_name(alias) or not isinstance(selector, dict):
            raise VolumeSelectorError("Each volume alias must be a logical name with a selector object")
        if selector.keys() == {"volume_id"}:
            identity = selector["volume_id"]
            try:
                parsed = str(UUID(identity)) if isinstance(identity, str) and len(identity) == 36 else None
            except ValueError:
                parsed = None
            if parsed is None or parsed != identity.lower():
                raise VolumeSelectorError("volume_id must be a UUID")
            result[alias] = {"volume_id": parsed}
        elif selector.keys() == {"create"}:
            create = selector["create"]
            if not isinstance(create, dict) or create.keys() != {"backend", "name", "size_gib"}:
                raise VolumeSelectorError("create requires exactly backend, name and size_gib")
            if create["backend"] not in ("cinder", "manila") or not valid_volume_name(create["name"]):
                raise VolumeSelectorError("create requires a supported backend and logical volume name")
            size = create["size_gib"]
            if type(size) is not int or size < 1:
                raise VolumeSelectorError("size_gib must be a positive integer")
            result[alias] = {"create": dict(create)}
        else:
            raise VolumeSelectorError("Select exactly one of volume_id or create")
    return result


def check_selector_limits(selectors: dict, expected_aliases: set[str] | None = None) -> None:
    if len(selectors) > MAX_MOUNTS:
        raise VolumeSelectorError("At most eight volumes are permitted", code="devcontainer_policy_denied")
    if expected_aliases is not None and selectors.keys() != expected_aliases:
        raise VolumeSelectorError("Volume aliases must match the sealed job mounts exactly")
    ids = {selector["volume_id"] for selector in selectors.values() if "volume_id" in selector}
    creates = [selector["create"] for selector in selectors.values() if "create" in selector]
    if len(ids) + len(creates) != len(selectors):
        raise VolumeSelectorError("Cannot select the same volume ID twice")
    if any(create["size_gib"] > MAX_CREATE_GIB for create in creates):
        raise VolumeSelectorError("New volume exceeds 100 GiB", code="volume_size_limit", status=413)
