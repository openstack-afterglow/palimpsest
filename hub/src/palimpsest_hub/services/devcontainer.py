"""Pure JSONC conversion and managed OCI environment projection for Hub CPU dev VMs."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from urllib.parse import urlsplit

from palimpsest_local.hub_volume_selectors import MAX_MOUNTS
from palimpsest_local.hub_volume_selectors import VOLUME_POLICY_VERSION as VOLUME_POLICY_VERSION
from palimpsest_local.runtime_types import RunVolumeIntent

POLICY_VERSION = 1
MOUNT_FIELDS = frozenset(("type", "source", "target", "readonly"))
MOUNT_ROOTS = frozenset(("workspaces", "mnt", "data", "opt", "srv"))
MAX_CONFIG_BYTES = 64 * 1024
KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
TARGET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
USER = re.compile(r"[A-Za-z0-9_.-]{1,256}")
NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
URI = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:(?:[A-Za-z0-9:/?#\[\]@!$&'()*+,;=._~-]|%[0-9a-fA-F]{2})+")
NEWLINE = re.compile(r"\r\n?|\n")
NESTED_CONFIG = re.compile(r"\.devcontainer/[^/]+/devcontainer\.json")
PRIMARY_CONFIG = (".devcontainer/devcontainer.json", ".devcontainer.json")
ROOT_TOKEN = "${localWorkspaceFolder}"
RESERVED_EXACT = frozenset(
    (
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "ENV",
        "BASH_ENV",
        "PYTHONPATH",
        "PYTHONHOME",
        "PATH",
        "PROMPT_COMMAND",
        "SHELLOPTS",
        "BASHOPTS",
        "PS4",
        "GLIBC_TUNABLES",
        "NODE_OPTIONS",
        "PERL5OPT",
        "RUBYOPT",
        "PYTHONSTARTUP",
        "IFS",
        "TMPDIR",
    )
)
RESERVED_PREFIX = ("PALIMPSEST_", "LD_", "DYLD_", "SSH_", "MALLOC_", "GIT_", "BASH_FUNC_")
_DEFAULT_ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/"}
_MAX_EFFECTIVE_ENV_BYTES = 16 * 1024
DENIED = frozenset(
    (
        "initializeCommand",
        "onCreateCommand",
        "updateContentCommand",
        "postCreateCommand",
        "postStartCommand",
        "postAttachCommand",
        "waitFor",
        "features",
        "overrideFeatureInstallOrder",
        "mounts",  # Recognized but denied by the original converter policy.
        "workspaceMount",
        "privileged",
        "capAdd",
        "securityOpt",
        "runArgs",
        "appPort",
        "portsAttributes",
        "otherPortsAttributes",
        "secrets",
    )
)
UNSUPPORTED = frozenset(
    (
        "image",
        "dockerComposeFile",
        "service",
        "runServices",
        "updateRemoteUserUID",
        "userEnvProbe",
        "overrideCommand",
        "shutdownAction",
        "init",
        "hostRequirements",
    )
)


def controls(value: str, *, allowed: str = "") -> bool:
    return any(unicodedata.category(char) == "Cc" and char not in allowed for char in value)


def config_layout(value: str) -> bool:
    return value in PRIMARY_CONFIG or NESTED_CONFIG.fullmatch(value) is not None


def config_path(value: str) -> bool:
    return (
        len(value.encode("utf-8", errors="surrogatepass")) <= 1024
        and not controls(value)
        and "\\" not in value
        and "${" not in value
        and not any(unicodedata.category(char) == "Cs" for char in value)
        and config_layout(value)
        and (value in PRIMARY_CONFIG or value.split("/")[1] not in (".", "..", ".git"))
    )


def reserved(key: str) -> bool:
    return key in RESERVED_EXACT or key.startswith(RESERVED_PREFIX)


def workspace(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.startswith("/")
        and not controls(value)
        and "\\" not in value
        and not any(part in ("", ".", "..") for part in value[1:].split("/"))
        and value.split("/")[1] not in ("dev", "proc", "sys", "run", "etc", ".palimpsest")
        and not any(
            value == root or value.startswith(root + "/")
            for root in ("/var/lib/cloud", "/var/lib/palimpsest", "/var/lib/palimpsest-instance")
        )
    )


def user(value: object) -> bool:
    """Validate selector syntax only; the guest must resolve accounts and reject UID 0 aliases."""
    return (
        isinstance(value, str)
        and bool(USER.fullmatch(value))
        and value not in ("root", ".", "..")
        and (not value.isdecimal() or 0 < int(value) < 4294967295)
    )


@dataclass(frozen=True, slots=True)
class Diagnostic:
    code: str
    pointer: str
    message: str
    line: int | None = None
    column: int | None = None


class DevcontainerError(ValueError):
    def __init__(self, diagnostics: list[Diagnostic], *, path: str | None = None, status: int = 422):
        super().__init__(diagnostics[0].message)
        self.status = status
        self.detail = {
            "code": diagnostics[0].code,
            "path": path if path is not None and config_path(path) else None,
            "diagnostics": [asdict(item) for item in diagnostics[:32]],
            "truncated": len(diagnostics) > 32,
        }


@dataclass(frozen=True, slots=True)
class BuildInputs:
    dockerfile: str
    context: str
    args: tuple[tuple[str, str], ...] = field(repr=False)
    target: str | None = None


@dataclass(frozen=True, slots=True)
class MountIntent:
    source: str
    target: str
    readonly: bool


@dataclass(frozen=True, slots=True)
class DevInputs:
    name: str | None = None
    workspace: str | None = None
    workload_user: str | None = None
    session_user: str | None = None
    workload_env: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    session_env: tuple[tuple[str, str | None], ...] = field(default=(), repr=False)
    mounts: tuple[MountIntent, ...] | None = field(default=None, repr=False)

    def to_dict(self) -> dict:
        return {
            key: dict(value) if key.endswith("_env") else list(value) if key == "mounts" else value
            for key, value in asdict(self).items()
            if value is not None and (value != () or key == "mounts")
        }


@dataclass(frozen=True, slots=True)
class Plan:
    build: BuildInputs
    dev: DevInputs
    notices: tuple[Diagnostic, ...]
    version: int = POLICY_VERSION

    @property
    def digest(self) -> str:
        build = {"dockerfile": self.build.dockerfile, "context": self.build.context}
        if self.build.args:
            build["args"] = dict(self.build.args)
        if self.build.target is not None:
            build["target"] = self.build.target
        return digest_json({"version": self.version, "build": build, "dev": self.dev.to_dict()})


def digest_json(value: dict) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


class _Parser:
    """Scan structure before materializing containers; positions use decoded character offsets."""

    def __init__(self, text: str, path: str):
        self.text = text
        self.path = path
        self.at = 0
        self.line_starts = [0, *(match.end() for match in NEWLINE.finditer(text))]
        self.count = 0
        self.positions: dict[tuple[str, ...], tuple[int, int]] = {}

    def diagnostic(self, code: str, pointer: str, reason: str, at: int) -> Diagnostic:
        line = bisect_right(self.line_starts, at)
        return Diagnostic(code, pointer, reason, line, at - self.line_starts[line - 1] + 1)

    def fail(self, reason: str, *, limit: bool = False) -> None:
        code = "devcontainer_limit" if limit else "devcontainer_invalid"
        raise DevcontainerError([self.diagnostic(code, "", reason, self.at)], path=self.path)

    def skip(self) -> None:
        while self.at < len(self.text):
            if self.text[self.at] in " \t\r\n":
                self.at += 1
            elif self.text.startswith("//", self.at):
                found = NEWLINE.search(self.text, self.at + 2)
                self.at = len(self.text) if found is None else found.end()
            elif self.text.startswith("/*", self.at):
                found = self.text.find("*/", self.at + 2)
                if found < 0:
                    self.fail("Unterminated block comment")
                self.at = found + 2
            else:
                break

    def take(self, char: str) -> bool:
        if self.text.startswith(char, self.at):
            self.at += len(char)
            return True
        return False

    def budget(self) -> None:
        self.count += 1
        if self.count > 1024:
            self.fail("JSONC exceeds 1024 values and keys", limit=True)

    def string(self, *, key: bool = False) -> str:
        if not self.take('"'):
            self.fail("Expected a JSON string")
        limit = 128 if key else 4096
        # A JSON escape uses at most six raw characters per decoded UTF-8 byte.
        # Bound the individual token before asking the Unicode decoder to allocate.
        maximum = self.at + 6 * limit + 1
        text = self.text if maximum >= len(self.text) else self.text[self.at : maximum]
        start = self.at if text is self.text else 0
        try:
            value, stop = json.decoder.scanstring(text, start, True)
        except ValueError as exc:
            if text is not self.text and str(exc).startswith("Unterminated string"):
                self.fail("JSONC key or string exceeds its UTF-8 byte limit", limit=True)
            self.fail("Invalid JSON string")
        if text is not self.text:
            stop += self.at
        try:
            length = len(value.encode())
        except UnicodeEncodeError:
            self.fail("Invalid Unicode surrogate")
        if length > (128 if key else 4096):
            self.fail("JSONC key or string exceeds its UTF-8 byte limit", limit=True)
        if key and controls(value):
            self.fail("JSONC key contains a control character")
        self.at = stop
        return value

    def value(self, path: tuple[str, ...] = (), depth: int = 1, key_at: int | None = None):
        self.skip()
        self.budget()
        if depth > 16:
            self.fail("JSONC exceeds depth 16", limit=True)
        self.positions[path] = (self.at if key_at is None else key_at, self.at)
        if self.take("{"):
            result = {}
            self.skip()
            if self.take("}"):
                return result
            while True:
                if len(result) == 128:
                    self.fail("JSONC object exceeds 128 members", limit=True)
                self.budget()
                start = self.at
                key = self.string(key=True)
                if key in result:
                    self.at = start
                    self.fail("Duplicate JSONC key")
                self.skip()
                if not self.take(":"):
                    self.fail("Expected a colon after a JSON key")
                result[key] = self.value((*path, key), depth + 1, start)
                self.skip()
                if self.take("}"):
                    return result
                if not self.take(","):
                    self.fail("Expected a comma or closing brace")
                self.skip()
                if self.text.startswith("}", self.at):
                    self.fail("Trailing commas are not accepted")
        if self.take("["):
            items = []
            self.skip()
            if self.take("]"):
                return items
            while True:
                if len(items) == 128:
                    self.fail("JSONC array exceeds 128 members", limit=True)
                items.append(self.value((*path, str(len(items))), depth + 1))
                self.skip()
                if self.take("]"):
                    return items
                if not self.take(","):
                    self.fail("Expected a comma or closing bracket")
                self.skip()
                if self.text.startswith("]", self.at):
                    self.fail("Trailing commas are not accepted")
        if self.text.startswith('"', self.at):
            return self.string()
        for literal, value in (("true", True), ("false", False), ("null", None)):
            if self.take(literal):
                return value
        number = NUMBER.match(self.text, self.at)
        if number is not None:
            self.at = number.end()
            # The only admitted numeric field is a TCP port, never longer than five digits.
            token = number[0]
            return int(token) if len(token) <= 5 and token.isdecimal() else object()
        self.fail("Expected a JSON value")


def _build_path(value: str, selected_path: str) -> str | None:
    if not value or value.startswith("/") or "\\" in value or controls(value):
        return None
    anchored = value == ROOT_TOKEN or value.startswith(ROOT_TOKEN + "/")
    parts = [] if anchored else selected_path.split("/")[:-1]
    if anchored:
        value = "." if value == ROOT_TOKEN else value[len(ROOT_TOKEN) + 1 :]
    ascending = not anchored
    for part in value.split("/"):
        if not part or re.match(r"[A-Za-z]:", part):
            return None
        if part == ".":
            continue
        if part == "..":
            if not ascending or not parts:
                return None
            parts.pop()
        elif part == ".git":
            return None
        else:
            ascending = False
            parts.append(part)
    path = "/".join(parts) or "."
    return path if len(path.encode()) <= 1024 else None


def _session_env(workload, overrides):
    session = workload.copy()
    for key, value in overrides:
        if value is None:
            session.pop(key, None)
        else:
            session[key] = value
    return session


def _env_too_large(workload, session):
    return (
        sum(len(k) + 1 + len(v.encode()) for env in (workload, session) for k, v in env.items())
        > _MAX_EFFECTIVE_ENV_BYTES
    )


def mount_policy_enabled(version: int, enabled: bool) -> bool:
    return type(version) is int and (version == POLICY_VERSION or enabled and version == VOLUME_POLICY_VERSION)


def profile_digest(version: int, profile: dict) -> str:
    return digest_json(profile if version == POLICY_VERSION else {"version": version, "profile": profile})


def mount_target_allowed(target: str, cwd: str | None) -> bool:
    parts = target[1:].split("/")
    # /home alone is not an allowlist. /home/<account>/<child> is only a
    # candidate; the trusted guest must prove the verified workload home.
    return (parts[0] in MOUNT_ROOTS and len(parts) >= 2 or parts[0] == "home" and len(parts) >= 3) and (
        cwd is None or cwd != target and not cwd.startswith(target + "/")
    )


def _mount_intents(value, cwd, report, literal):
    if not isinstance(value, list):
        report("mounts", "Expected an array of mount intents")
        return ()
    mounts = []
    names = set()
    targets = set()
    for index, item in enumerate(value):
        key = ("mounts", str(index))
        if not literal(item, key):
            continue
        if isinstance(item, str):
            tokens = {}
            for token in item.split(","):
                name, separator, argument = token.partition("=")
                if (
                    not name
                    or name in tokens
                    or name != name.strip()
                    or (separator and (not argument or "=" in argument or argument != argument.strip()))
                    or any(char in token for char in ("'", '"', "\\"))
                    or controls(token)
                ):
                    report(key, "Invalid mount token")
                    break
                tokens[name] = argument if separator else True
            else:
                _append_mount(tokens, key, cwd, mounts, names, targets, report, literal, string=True)
        elif isinstance(item, dict):
            _append_mount(item, key, cwd, mounts, names, targets, report, literal)
        else:
            report(key, "Expected a mount object or token string")
    if len(value) > MAX_MOUNTS:
        report("mounts", "At most eight volumes are permitted", kind="policy_denied")
    return tuple(mounts)


def _append_mount(item, key, cwd, mounts, names, targets, report, literal, *, string=False):
    kind, source, target = (item.get(field) for field in ("type", "source", "target"))
    readonly = item.get("readonly", False)
    if not all(
        literal(value, key if string else (*key, field))
        for field, value in (("type", kind), ("source", source), ("target", target), ("readonly", readonly))
    ):
        return
    if (
        not isinstance(kind, str)
        or not kind
        or not isinstance(target, str)
        or not target
        or ("source" in item and (not isinstance(source, str) or not source))
        or type(readonly) is not bool
    ):
        report(key, "Expected type and target strings, a named source for volumes and a boolean or bare readonly")
        return
    if kind != "volume":
        report(key, "Only named volume mounts are permitted", kind="policy_denied")
        return
    if item.keys() - MOUNT_FIELDS:
        report(key, "Unsupported mount option", kind="unsupported")
        return
    try:
        intent = RunVolumeIntent(source, target, read_only=readonly)
    except (TypeError, ValueError) as exc:
        report(key, str(exc))
        return
    if controls(target) or "\\" in target or ":" in target or len(target.encode("utf-8")) > 1024:
        report(key, "run volume intent has an invalid target")
        return
    if source in names:
        report(key, "--volume cannot repeat a volume name")
    elif target in targets:
        report(key, "--volume cannot repeat a guest target", kind="policy_denied")
    elif not mount_target_allowed(target, cwd):
        report(key, "Mount target is outside the permitted guest paths or covers the workspace", kind="policy_denied")
    elif any(target.startswith(path + "/") or path.startswith(target + "/") for path in targets):
        report(key, "Mount targets cannot overlap", kind="policy_denied")
    names.add(source)
    targets.add(target)
    mounts.append(MountIntent(intent.name, intent.target, intent.read_only))


def convert(config_bytes: bytes, selected_path: str, policy_version: int = POLICY_VERSION) -> Plan:
    if not config_path(selected_path):
        raise DevcontainerError([Diagnostic("devcontainer_invalid", "", "Unsupported config path")])
    if not mount_policy_enabled(policy_version, True):
        raise DevcontainerError(
            [Diagnostic("devcontainer_policy_denied", "", "Unsupported devcontainer policy")], path=selected_path
        )
    if len(config_bytes) > MAX_CONFIG_BYTES:
        raise DevcontainerError(
            [Diagnostic("devcontainer_limit", "", "Config exceeds 64 KiB")], path=selected_path, status=413
        )
    try:
        text = config_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise DevcontainerError(
            [Diagnostic("devcontainer_invalid", "", "Config is not valid UTF-8")], path=selected_path
        ) from None
    parser = _Parser(text, selected_path)
    data = parser.value()
    parser.skip()
    if not isinstance(data, dict) or parser.at != len(text):
        parser.fail("Expected exactly one JSONC object")
    errors, notices = [], []

    def report(key, message, *, kind="invalid", location=None, at_key=False):
        if isinstance(key, str):
            key = (key,)
        # Untrusted object/map member names are positions, not pointer text.
        offsets = parser.positions.get(key if location is None else location, (0, 0))
        at = offsets[0 if at_key else 1]
        pointer = "/" + "/".join(key) if key else ""
        item = parser.diagnostic("devcontainer_" + kind, pointer, message, at)
        (notices if kind == "ignored_annotation" else errors).append(item)

    def literal(value, key, *, location=None, allow_path_token=False):
        if (
            isinstance(value, str)
            and "${" in value
            and not (
                allow_path_token
                and (value == ROOT_TOKEN or value.startswith(ROOT_TOKEN + "/"))
                and "${" not in value[len(ROOT_TOKEN) :]
            )
        ):
            report(key, "Variable substitution is not supported", kind="unsupported", location=location)
            return False
        return True

    def mapping(value, key, *, nullable=False, args=False):
        if not isinstance(value, dict):
            report(key, "Expected an object of literal strings")
            return ()
        if len(value) > 64:
            report(key, "Map exceeds 64 entries", kind="limit")
        for name, item in value.items():
            location = (*key, name)
            if "${" in name:
                report(
                    key, "Variable substitution is not supported", kind="unsupported", location=location, at_key=True
                )
            elif not KEY.fullmatch(name):
                report(key, "Invalid map key", location=location, at_key=True)
            elif name.startswith("BUILDKIT_") if args else reserved(name):
                report(key, "Reserved map key is not permitted", kind="policy_denied", location=location, at_key=True)
            if not literal(item, key, location=location):
                continue
            if not (item is None and nullable) and (not isinstance(item, str) or controls(item, allowed="\t\n")):
                report(key, "Expected a literal string without control characters", location=location)
        return tuple(sorted(value.items()))

    build = data.get("build", {})
    if not isinstance(build, dict):
        report("build", "Expected a build object")
        build = {}
    legacy = "dockerFile" in data
    if legacy and ("dockerfile" in build or "context" in build):
        report("build", "Legacy and modern build paths cannot be combined", kind="conflict")
    if not legacy and "context" in data:
        report("context", "Legacy context requires dockerFile")
    dockerfile = data.get("dockerFile") if legacy else build.get("dockerfile")
    context = data.get("context", ".") if legacy else build.get("context", ".")

    def resolve(value, key, *, docker=False):
        if not literal(value, key, allow_path_token=True):
            return None
        path = _build_path(value, selected_path) if isinstance(value, str) else None
        if path is None or (docker and path == "."):
            report(
                key, "Dockerfile is required inside the checkout" if docker else "Context must stay inside the checkout"
            )
        return path

    dockerfile = resolve(dockerfile, ("dockerFile",) if legacy else ("build", "dockerfile"), docker=True)
    context = resolve(context, ("context",) if legacy else ("build", "context"))
    args = ()
    target = None
    for key, value in build.items():
        pointer = ("build", key)
        if key in ("dockerfile", "context"):
            if legacy:
                literal(value, pointer, allow_path_token=True)
        elif key == "args":
            args = mapping(value, pointer, args=True)
        elif key == "target":
            if literal(value, pointer):
                if not isinstance(value, str) or not TARGET.fullmatch(value):
                    report(pointer, "Invalid Dockerfile target")
                else:
                    target = value
        else:
            known = key in ("options", "cacheFrom")
            report(
                pointer if known else ("build",),
                "Unsupported build field",
                kind="unsupported",
                location=pointer,
                at_key=True,
            )
    profile = {}
    for key, value in data.items():
        if key in ("build", "dockerFile", "context"):
            continue
        if key == "mounts" and policy_version == VOLUME_POLICY_VERSION:
            cwd = data.get("workspaceFolder")
            profile["mounts"] = _mount_intents(value, cwd if workspace(cwd) else None, report, literal)
        elif key in DENIED:
            report(key, "Field is denied in the managed CPU development lane", kind="policy_denied")
        elif key in UNSUPPORTED:
            report(key, "Unsupported devcontainer field", kind="unsupported")
        elif key in ("containerEnv", "remoteEnv"):
            profile["session_env" if key == "remoteEnv" else "workload_env"] = mapping(
                value, (key,), nullable=key == "remoteEnv"
            )
        elif key == "forwardPorts":
            if (
                not isinstance(value, list)
                or len(value) > 16
                or any(type(p) is not int or not 1024 <= p <= 65535 for p in value)
                or len(set(value)) != len(value)
            ):
                report(key, "Expected at most 16 distinct integer TCP ports from 1024 to 65535")
            elif value:
                report(key, "TCP forwarding is disabled in this lane", kind="policy_denied")
        elif key in ("name", "workspaceFolder", "containerUser", "remoteUser", "$schema", "customizations"):
            if not literal(value, key):
                continue
            if key == "name":
                if not isinstance(value, str) or not 1 <= len(value.encode()) <= 128 or controls(value):
                    report(key, "Expected a plain-text name of 1–128 UTF-8 bytes")
                else:
                    profile["name"] = value
            elif key == "workspaceFolder":
                if not workspace(value):
                    report(key, "Workspace must be a canonical absolute path outside protected trees")
                else:
                    profile["workspace"] = value
            elif key in ("containerUser", "remoteUser"):
                if not user(value):
                    report(key, "Expected a non-root account name or decimal UID", kind="policy_denied")
                else:
                    profile["workload_user" if key == "containerUser" else "session_user"] = value
            elif key == "$schema":
                try:
                    uri = urlsplit(value) if isinstance(value, str) and URI.fullmatch(value) else None
                    valid = uri is not None and (uri.scheme not in ("http", "https") or bool(uri.hostname))
                    if valid and uri.netloc:
                        _ = uri.port  # Validate the optional URI port syntax.
                except ValueError:
                    valid = False
                if not valid:
                    report(key, "Expected an absolute schema URI")
                else:
                    report(key, "Schema annotation ignored; it was not fetched", kind="ignored_annotation")
            elif isinstance(value, dict) and not value:
                report(key, "Empty customizations ignored", kind="ignored_annotation")
            else:
                report(key, "Only empty customizations are supported", kind="unsupported")
        else:
            report((), "Unsupported devcontainer field", kind="unsupported", location=(key,), at_key=True)

    def order(item):
        return item.pointer, item.code, item.line, item.column

    if not errors:
        workload = {**_DEFAULT_ENV, **dict(profile.get("workload_env", ()))}
        session = _session_env(workload, profile.get("session_env", ()))
        if _env_too_large(workload, session):
            report((), "Effective environment exceeds 16 KiB", kind="policy_denied")

    if errors:
        raise DevcontainerError(sorted(errors, key=order), path=selected_path)
    return Plan(
        BuildInputs(dockerfile, context, args, target),
        DevInputs(**profile),
        tuple(sorted(notices, key=order)),
        version=policy_version,
    )


@dataclass(frozen=True, slots=True)
class Projection:
    workspace: str
    workload_user: str
    session_user: str
    workload_env: dict[str, str] = field(repr=False)
    session_env: dict[str, str] = field(repr=False)
    excluded_oci_env: bool


def project(profile: dict, runtime: dict) -> Projection:
    """Apply a stored, validated profile to proven OCI runtime metadata only."""
    cwd = profile.get("workspace") or runtime["working_dir"]
    if cwd in ("", "/"):
        cwd = "/workspace"
    workload_user = profile.get("workload_user") or runtime["user"]
    session_user = profile.get("session_user") or workload_user

    def fail(message):
        raise DevcontainerError([Diagnostic("devcontainer_policy_denied", "", message)])

    if not workspace(cwd) or not user(workload_user) or not user(session_user):
        fail("Managed workspace and non-root identities are required")
    workload = _DEFAULT_ENV.copy()
    seen = set()
    excluded = False
    for entry in runtime["env"]:
        key, separator, value = entry.partition("=")
        if not separator or not KEY.fullmatch(key) or len(key) > 128 or key in seen or controls(value, allowed="\t\n"):
            fail("Invalid, duplicate or oversized OCI environment entry")
        seen.add(key)
        if key != "PATH" and reserved(key):
            excluded = True
        else:
            workload[key] = value
    workload_overrides = profile.get("workload_env", {})
    session_overrides = profile.get("session_env", {})
    if any(reserved(key) for overrides in (workload_overrides, session_overrides) for key in overrides):
        fail("Reserved map key is not permitted")
    workload.update(workload_overrides)
    session = _session_env(workload, session_overrides.items())
    if _env_too_large(workload, session):
        fail("Effective environment exceeds 16 KiB")
    return Projection(cwd, workload_user, session_user, workload, session, excluded)
