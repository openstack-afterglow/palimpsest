"""Logical names shared by local volumes and Hub mount aliases, not identities."""

import re

_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,62}$")


def valid_volume_name(value: object) -> bool:
    return isinstance(value, str) and _NAME.fullmatch(value) is not None
