"""Service-local oslo.policy decisions; identity and resource boundaries live in auth/registry."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from threading import RLock, get_ident

import yaml
from fastapi import HTTPException
from oslo_config import cfg
from oslo_policy import _parser, opts, policy

from palimpsest_hub.config import get_settings

DEFAULT_POLICY_FILE = "/etc/palimpsest/policy.yaml"
_LOCK = RLock()
_READ = "role:reader or role:member or role:manager or role:admin"
_WRITE = "role:member or role:manager or role:admin"
_MANAGE = "role:manager or role:admin"
_CHECKS = {
    "packages:inventory": _READ,
    "packages:read": _READ,
    "packages:write": _WRITE,
    "images:migration_read": _READ,
    "images:migration_register": _WRITE,
    "images:composition_read": _READ,
    "images:composition_create": _WRITE,
    "cache:read": _READ,
    "cache:write": _WRITE,
    "keys:issue": _WRITE,
    "keys:list": _READ,
    "keys:revoke": _WRITE,
    "keys:revoke_own": _READ,  # Emergency self-revocation keeps its reader role floor.
    "system:manage": "role:admin",
    "packages:delete": _MANAGE,
    "packages:manage": _MANAGE,
    "packages:manage_own": _WRITE,
}
ACTIONS = tuple(sorted(_CHECKS))
KEY_ACTIONS = frozenset({"packages:inventory", "packages:read", "packages:write", "cache:read", "cache:write"})
SYSTEM_ACTIONS = frozenset({"system:manage"})
READ_ACTIONS = frozenset(
    {
        "packages:inventory",
        "packages:read",
        "images:migration_read",
        "images:composition_read",
        "cache:read",
        "keys:list",
    }
)
# A mutation intentionally available to full human readers, not a read action.
SELF_REVOCATION_ACTIONS = frozenset({"keys:revoke_own"})
WRITE_ACTIONS = frozenset(
    {
        "packages:write",
        "images:migration_register",
        "images:composition_create",
        "cache:write",
        "packages:manage_own",
        "keys:issue",
        "keys:revoke",
    }
)
MANAGE_ACTIONS = frozenset({"packages:delete", "packages:manage"})
PROJECT_READ_ROLES = frozenset({"reader", "member", "manager", "admin"})
PROJECT_WRITE_ROLES = frozenset({"member", "manager", "admin"})
PROJECT_MANAGE_ROLES = frozenset({"manager", "admin"})


def list_rules():
    return [
        policy.RuleDefault(
            name,
            check,
            description=("System-only " if name in SYSTEM_ACTIONS else "Project-local ")
            + name
            + "; native ownership and credential limits always apply.",
            scope_types=["project"],
        )
        for name, check in _CHECKS.items()
    ]


class _ParseErrors:
    """Observe native parser errors for this reload thread, forwarding all logging."""

    def __init__(self, logger):
        self.logger = logger
        self.owner = get_ident()
        self.failed = False

    def __getattr__(self, name):
        return getattr(self.logger, name)

    def error(self, *args, **kwargs):
        if get_ident() == self.owner:
            self.failed = True
        return self.logger.error(*args, **kwargs)

    def exception(self, *args, **kwargs):
        if get_ident() == self.owner:
            self.failed = True
        return self.logger.exception(*args, **kwargs)


class _StrictEnforcer(policy.Enforcer):
    """Validate document types and native parse diagnostics, never expressions."""

    def _record_file_rules(self, data, overwrite=False):
        document = yaml.safe_load(data)
        if not isinstance(document, dict) or any(
            not isinstance(name, str) or not name.strip() or not isinstance(check, str)
            for name, check in document.items()
        ):
            raise ValueError("Policy must map nonempty rule names to string checks")
        original = _parser.LOG
        observed = _ParseErrors(original)
        _parser.LOG = observed
        try:
            result = super()._record_file_rules(data, overwrite)
            if observed.failed:
                raise ValueError("Native policy parser rejected a check")
            return result
        finally:
            _parser.LOG = original

    def load_rules(self, force_reload=False):
        # enforce() reloads on every authorize(); validate each reloaded graph.
        super().load_rules(force_reload)
        _validate_native_rule_graph(self)


def _validate_native_rule_graph(engine) -> None:
    """Walk native parsed checks including negation singular child."""
    from oslo_policy import _checks as _native_checks

    complete: set[str] = set()

    def visit_rule(name: str, active: frozenset[str]) -> None:
        if name not in engine.rules or name in active:
            raise ValueError("Undefined or cyclic native policy reference")
        if name in complete:
            return
        visit_check(engine.rules[name], active | {name})
        complete.add(name)

    def visit_check(check, active: frozenset[str]) -> None:
        if isinstance(check, _native_checks.RuleCheck):
            visit_rule(check.match, active)
        elif isinstance(check, _native_checks.NotCheck):
            visit_check(check.rule, active)
        else:
            for child in getattr(check, "rules", ()):
                visit_check(child, active)

    for _name in engine.rules:
        visit_rule(_name, frozenset())


@lru_cache(maxsize=8)
def _enforcer(policy_file: str, policy_dirs: tuple[str, ...]):
    conf = cfg.ConfigOpts()
    opts.set_defaults(conf, policy_file=policy_file)
    conf([], project="palimpsest", default_config_files=[])
    conf.set_override("policy_dirs", list(policy_dirs), group="oslo_policy")
    engine = _StrictEnforcer(conf)
    engine.register_defaults(list_rules())
    return engine


def get_enforcer():
    settings = get_settings()
    return _enforcer(settings.oslo_policy_policy_file, tuple(settings.oslo_policy_policy_dirs))


def allowed_actions(
    roles, project_id: str, user_id: str = "", *, system_admin: bool = False, read_only: bool = False
) -> frozenset[str]:
    """Evaluate exact current native roles; personal metadata is not an authority fallback."""
    if not project_id:
        return frozenset()
    roles = frozenset(roles)
    ceiling = set()
    if roles & PROJECT_READ_ROLES:
        ceiling.update(READ_ACTIONS | SELF_REVOCATION_ACTIONS)
    if roles & PROJECT_WRITE_ROLES:
        ceiling.update(WRITE_ACTIONS)
    if roles & PROJECT_MANAGE_ROLES:
        ceiling.update(MANAGE_ACTIONS)
    if system_admin:
        ceiling.update(SYSTEM_ACTIONS)
    if read_only:
        ceiling.intersection_update(READ_ACTIONS)
    actions = tuple(action for action in ACTIONS if action in ceiling)
    creds = {
        "roles": list(roles),
        "project_id": project_id,
        "user_id": user_id,
    }
    return _evaluate_actions(actions, {"project_id": project_id, "user_id": user_id}, creds)


def _evaluate_actions(actions, target, creds):
    with _LOCK:
        try:
            settings = get_settings()
            # Missing default is normal; a typo in an explicit custom path is not.
            if (
                settings.oslo_policy_policy_file != DEFAULT_POLICY_FILE
                and not Path(settings.oslo_policy_policy_file).is_file()
            ):
                raise ValueError("Configured policy file is unavailable")
            for _directory in tuple(settings.oslo_policy_policy_dirs or ()):
                if not Path(_directory).is_dir():
                    raise ValueError("Configured policy directory is unavailable")
            engine = get_enforcer()
            engine.load_rules()
            engine.check_rules(raise_on_violation=True)
            _validate_native_rule_graph(engine)
            return frozenset(action for action in actions if engine.authorize(action, target, creds))
        except Exception:
            # Never retain partially loaded rules or a cached malformed file after failure.
            _enforcer.cache_clear()
            raise HTTPException(status_code=503, detail="Palimpsest authorization policy unavailable") from None
