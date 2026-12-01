"""Palimpsest Kolla role lifecycle contracts: source pin, ports, Redis/Valkey
wiring, Keystone registration, bootstrap, and HAProxy public routing.

Recovered from the Afterglow monorepo's removed scripts/kolla-contract.test.js
(git show 249dd697) and rewritten against files this repo owns directly, with
no dependency on an Afterglow checkout. Assertions that exercised Afterglow-
owned files (the afterglow role, deploy/kolla/site.yml, and
globals.afterglow.sample.yml) or the retired per-service "*-kolla" PyPI
distribution model are intentionally not reproduced here; they are either out
of this repo's ownership or describe a packaging mechanism this repo no
longer uses (see pyproject.toml's wheel shared-data target).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
ROLE_DIR = REPO_ROOT / "deploy" / "kolla" / "ansible" / "roles" / "palimpsest"

defaults_text = (ROLE_DIR / "defaults" / "main.yml").read_text(encoding="utf-8")
defaults_yaml = yaml.safe_load(defaults_text)
precheck_text = (ROLE_DIR / "tasks" / "precheck_controller.yml").read_text(encoding="utf-8")
source_build_text = (ROLE_DIR / "tasks" / "source_build.yml").read_text(encoding="utf-8")
bootstrap_text = (ROLE_DIR / "tasks" / "bootstrap_service.yml").read_text(encoding="utf-8")
keystone_text = (ROLE_DIR / "tasks" / "preconditions_keystone.yml").read_text(encoding="utf-8")
database_preconditions_text = (ROLE_DIR / "tasks" / "preconditions_db.yml").read_text(encoding="utf-8")
loadbalancer_text = (ROLE_DIR / "tasks" / "loadbalancer.yml").read_text(encoding="utf-8")
validator_text = (ROLE_DIR / "files" / "validate_image_ref.py").read_text(encoding="utf-8")


def test_source_build_pins_immutable_commit_and_repo():
    assert re.search(r'^palimpsest_source_version: "[0-9a-f]{40}"$', defaults_text, re.MULTILINE)
    assert re.search(
        r'^palimpsest_source_repo: "https://github\.com/openstack-afterglow/palimpsest\.git"$',
        defaults_text,
        re.MULTILINE,
    )
    # Source-build fails closed on a dirty or wrong-SHA checkout rather than silently rebuilding.
    assert "Fail if existing Palimpsest checkout is dirty" in source_build_text
    assert "palimpsest_existing_git_status.stdout | trim | length == 0" in source_build_text
    assert "palimpsest_existing_head_sha.stdout | trim == palimpsest_source_version" in source_build_text
    assert "palimpsest_head_sha.stdout | trim == palimpsest_source_version" in source_build_text


def test_keystone_registers_dedicated_service_project_and_user():
    assert "type: palimpsest" in keystone_text
    assert "name: palimpsest" in keystone_text
    assert defaults_yaml["palimpsest_service_project_name"] == "palimpsest-service"
    assert defaults_yaml["palimpsest_keystone_user"] == "palimpsest"
    assert 'OS_PROJECT_NAME: "{{ palimpsest_service_project_name }}"' in defaults_text
    assert defaults_yaml["palimpsest_database_url"].startswith("mysql+asyncmy:")


def test_openstack_modules_run_inside_kolla_toolbox_not_on_deploy_hosts():
    # Kolla deploy hosts do not install the openstack.cloud collection; stock roles
    # run it in the kolla_toolbox container. A direct module key fails at task load.
    toolbox_modules = []
    for task_file in sorted((ROLE_DIR / "tasks").glob("*.yml")):
        for task in yaml.safe_load(task_file.read_text(encoding="utf-8")) or []:
            direct = [key for key in task if key.startswith("openstack.cloud.")]
            assert not direct, f"{task_file.name}: {task.get('name')} calls {direct} on the deploy host"
            if "kolla_toolbox" in task:
                toolbox_modules.append(task["kolla_toolbox"]["module_name"])
    assert "openstack.cloud.identity_user" in toolbox_modules
    assert "openstack.cloud.role_assignment" in toolbox_modules
    reader_grant = next(
        task
        for task in yaml.safe_load(keystone_text)
        if task.get("kolla_toolbox", {}).get("module_name") == "openstack.cloud.role_assignment"
    )
    assert reader_grant["kolla_toolbox"]["module_args"]["system"] == "all"
    assert reader_grant["kolla_toolbox"]["module_args"]["role"] == "reader"
    assert reader_grant["become"] is True


def test_keystone_provisioning_preserves_native_roles_without_service_role_creation_or_deletion():
    tasks = yaml.safe_load(keystone_text)
    registration = next(task for task in tasks if "ansible.builtin.import_role" in task)
    assert "service_ks_register_roles" not in registration["vars"]
    assert {user["role"] for user in registration["vars"]["service_ks_register_users"]} == {"admin"}
    modules = [task["kolla_toolbox"] for task in tasks if "kolla_toolbox" in task]
    assert {module["module_name"] for module in modules} == {
        "openstack.cloud.identity_user",
        "openstack.cloud.role_assignment",
    }
    assert all(module["module_args"]["state"] == "present" for module in modules)
    assignments = [module["module_args"] for module in modules if module["module_name"].endswith(".role_assignment")]
    assert [(args["role"], args.get("system"), args.get("project")) for args in assignments] == [
        ("reader", "all", None)
    ]
    assert not any(key in defaults_yaml for key in ("palimpsest_roles", "palimpsest_role_inferences"))


def test_kolla_default_policy_uses_registered_defaults_and_preserves_operator_edits():
    tasks = yaml.safe_load((ROLE_DIR / "tasks/config.yml").read_text(encoding="utf-8"))
    policy_tasks = [
        task
        for task in tasks
        if task.get("ansible.builtin.copy", {}).get("dest") == "{{ palimpsest_config_dir }}/policy/policy.yaml"
    ]
    assert len(policy_tasks) == 2
    supplied = next(task for task in policy_tasks if "src" in task["ansible.builtin.copy"])
    initialized = next(task for task in policy_tasks if "content" in task["ansible.builtin.copy"])
    assert "palimpsest_policy_source | length > 0" in supplied["when"]
    assert yaml.safe_load(initialized["ansible.builtin.copy"]["content"]) == {}
    assert initialized["ansible.builtin.copy"]["force"] is False


def test_bootstrap_runs_dedicated_command_without_automatic_data_migration():
    assert 'command: ["palimpsest-hub-bootstrap"]' in bootstrap_text
    assert 'OS_PROJECT_NAME: "{{ palimpsest_service_project_name }}"' in bootstrap_text
    assert "palimpsest-hub-migrate-data" not in bootstrap_text


def test_validator_recognizes_local_source_build_image_naming():
    assert "afterglow-local/palimpsest-hub-" in validator_text


def test_precheck_requires_stock_valkey_with_no_plugin_redis_fallback():
    assert "name: Precheck | Verify stock Kolla Valkey dependency" in precheck_text
    assert "enable_valkey | default(false) | bool" in precheck_text
    assert "groups.get('valkey', []) | length > 0" in precheck_text
    assert "valkey_master_password is defined and valkey_master_password | length > 0" in precheck_text
    assert "Deploy stock Kolla Valkey before enabling palimpsest; no plugin Redis fallback exists" in precheck_text
    entrypoint = yaml.safe_load((ROLE_DIR / "tasks/precheck.yml").read_text())
    controller_check = next(
        task for task in entrypoint if task.get("ansible.builtin.include_tasks") == "precheck_controller.yml"
    )
    assert (
        controller_check["when"]
        == '"palimpsest-hub-api" in palimpsest_local_services or "palimpsest-hub-worker" in palimpsest_local_services'
    )
    assert "tags: precheck" in precheck_text


def test_haproxy_public_route_defaults_are_disabled_and_combine_into_services():
    assert defaults_yaml["palimpsest_public_haproxy_enabled"] is False
    assert "else ''" in defaults_yaml["palimpsest_public_haproxy_fqdn"]
    assert "DATABASE_URL" not in str(defaults_yaml["palimpsest_haproxy_services"])
    assert defaults_yaml["palimpsest_haproxy_services"]["palimpsest-public"] == (
        "{{ palimpsest_public_haproxy_services['palimpsest-public'] }}"
    )
    public_haproxy = defaults_yaml["palimpsest_public_haproxy_services"]["palimpsest-public"]["haproxy"][
        "palimpsest-public"
    ]
    assert public_haproxy["external_fqdn"] == "{{ palimpsest_public_haproxy_fqdn }}"


def test_loadbalancer_task_wires_combined_haproxy_services_and_prunes_when_disabled():
    assert 'project_services: "{{ palimpsest_haproxy_services }}"' in loadbalancer_text
    assert "not (palimpsest_public_haproxy_enabled | bool)" in loadbalancer_text
    assert "ansible.builtin.include_role" in loadbalancer_text


def test_precheck_validates_public_hostname_matches_endpoint_url():
    assert "palimpsest_public_haproxy_fqdn is match(" in precheck_text
    assert (
        "(palimpsest_public_endpoint_url | regex_replace('/$', '')) == ('https://' ~ palimpsest_public_haproxy_fqdn)"
    ) in precheck_text


def _execute_public_route(tmp_path, variables):
    guards = []
    for source in (precheck_text, loadbalancer_text):
        task = next(task for task in yaml.safe_load(source) if "public route hostname" in task["name"])
        guards.append({**task, "register": f"guard_{len(guards)}", "ignore_errors": True})
    output = tmp_path / "rendered.json"
    tasks = [
        *guards,
        {
            "name": "Capture real Ansible role templating",
            "ansible.builtin.copy": {
                "dest": str(output),
                "mode": "0600",
                "content": "{{ {'fqdn': palimpsest_public_haproxy_fqdn, 'services': palimpsest_public_haproxy_services, 'guards_ok': [not (guard_0 is failed), not (guard_1 is failed)]} | to_json }}",
            },
        },
    ]
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars_files": [str(ROLE_DIR / "defaults" / "main.yml")],
                    "tasks": tasks,
                }
            ]
        )
    )
    extra = tmp_path / "variables.json"
    extra.write_text(json.dumps(variables))
    result = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", "-c", "local", str(playbook), "-e", "@" + str(extra)],
        env={
            **os.environ,
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "ansible-local"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "ansible-remote"),
            "ANSIBLE_NOCOLOR": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(output.read_text())


@pytest.mark.parametrize(
    ("endpoint", "expected"),
    [
        (None, ""),
        ("", ""),
        ("https://hub.example.test", "hub.example.test"),
        ("https://hub.example.test/", "hub.example.test"),
        ("https://Hub.Example.test", "Hub.Example.test"),
        ("http://hub.example.test", ""),
        ("https://hub.example.test:443", ""),
        ("https://hub.example.test:8020", ""),
        ("https://hub.example.test/path", ""),
        ("https://hub.example.test//", ""),
        ("https://hub.example.test?query=1", ""),
        ("https://hub.example.test?", ""),
        ("https://hub.example.test#fragment", ""),
        ("https://hub.example.test#", ""),
        ("https://user:password@hub.example.test", ""),
        ("https://user@hub.example.test", ""),
        ("https://[::1]", ""),
        ("https://hub.example.test\n", ""),
        (" https://hub.example.test", ""),
        ("not a URL", ""),
    ],
)
def test_ansible_public_route_derivation_fails_closed_without_precheck(tmp_path, endpoint, expected):
    variables = {
        "enable_palimpsest": True,
        "enable_palimpsest_hub_api": True,
        "palimpsest_public_haproxy_enabled": True,
        "kolla_external_fqdn": "main.example.test",
    }
    if endpoint is not None:
        variables["palimpsest_public_endpoint_url"] = endpoint
    rendered = _execute_public_route(tmp_path, variables)
    assert rendered["fqdn"] == expected
    # Rendering consumes the real role defaults independently of rejected guards.
    services = rendered["services"]
    public = services["palimpsest-public"]
    route = public["haproxy"]["palimpsest-public"]
    assert public["enabled"] is bool(expected)
    assert route["enabled"] is bool(expected)
    assert route["external_fqdn"] == expected
    assert rendered["guards_ok"] == [bool(expected), bool(expected)]


@pytest.mark.parametrize("exposure", [True, False])
@pytest.mark.parametrize("explicit", [None, "hub.example.test", "other.example.test"])
def test_ansible_public_route_preserves_opt_in_and_explicit_override(tmp_path, exposure, explicit):
    variables = {
        "enable_palimpsest": True,
        "enable_palimpsest_hub_api": True,
        "palimpsest_public_endpoint_url": "https://hub.example.test/",
        "palimpsest_public_haproxy_enabled": exposure,
    }
    if explicit is not None:
        variables["palimpsest_public_haproxy_fqdn"] = explicit
    rendered = _execute_public_route(tmp_path, variables)
    public = rendered["services"]["palimpsest-public"]
    assert public["enabled"] is exposure
    assert public["haproxy"]["palimpsest-public"]["enabled"] is exposure
    assert public["haproxy"]["palimpsest-public"]["external_fqdn"] == (explicit or "hub.example.test")
    assert rendered["guards_ok"] == [not exposure or explicit != "other.example.test"] * 2


def test_ansible_haproxy_only_guard_rejects_invalid_explicit_origin(tmp_path):
    rendered = _execute_public_route(
        tmp_path,
        {
            "enable_palimpsest": True,
            "enable_palimpsest_hub_api": True,
            "palimpsest_public_haproxy_enabled": True,
            "palimpsest_public_endpoint_url": "https://hub.example.test:443/",
            "palimpsest_public_haproxy_fqdn": "hub.example.test",
            "kolla_external_fqdn": "hub.example.test",
        },
    )
    assert rendered["guards_ok"] == [False, False]


def _execute_git_allow_list(tmp_path, variables):
    guard = next(task for task in yaml.safe_load(precheck_text) if "Git source host allow-list" in task["name"])
    output = tmp_path / "rendered.json"
    environment = yaml.safe_load(defaults_text)["palimpsest_hub_api_service"]["environment"]
    tasks = [
        {**guard, "register": "guard", "ignore_errors": True},
        {
            "name": "Capture the value the API container receives",
            "ansible.builtin.copy": {
                "dest": str(output),
                "mode": "0600",
                "content": "{{ {'env': rendered_env, 'ok': not (guard is failed)} | to_json }}",
            },
            "vars": {"rendered_env": environment["PALIMPSEST_HUB_GIT_ALLOWED_HOSTS"]},
        },
    ]
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "localhost",
                    "gather_facts": False,
                    "vars": {
                        "palimpsest_git_allowed_hosts": yaml.safe_load(defaults_text)["palimpsest_git_allowed_hosts"]
                    },
                    "tasks": tasks,
                }
            ]
        )
    )
    extra = tmp_path / "variables.json"
    extra.write_text(json.dumps(variables))
    result = subprocess.run(
        ["ansible-playbook", "-i", "localhost,", "-c", "local", str(playbook), "-e", "@" + str(extra)],
        env={
            **os.environ,
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "ansible-local"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "ansible-remote"),
            "ANSIBLE_NOCOLOR": "1",
        },
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads(output.read_text())


@pytest.mark.parametrize("hosts", [None, [], ["github.com"], ["github.com", "git.example.org:8443"]])
def test_ansible_git_allow_list_reaches_the_api_as_json_and_defaults_to_off(tmp_path, hosts):
    rendered = _execute_git_allow_list(tmp_path, {} if hosts is None else {"palimpsest_git_allowed_hosts": hosts})
    assert rendered["ok"] is True
    # pydantic-settings reads a tuple field from a JSON array; an empty array keeps the Git route off.
    assert json.loads(rendered["env"]) == (hosts or [])


@pytest.mark.parametrize(
    "hosts",
    [
        "github.com",
        {"github.com": 1},
        ["https://github.com"],
        ["github.com:0"],
        ["github.com:65536"],
        ["github.com:008443"],
        ["github.com/owner"],
        ["GitHub.com"],
        ["github.com", "github.com"],
        ["localhost"],
        ["bad_host.example"],
        ["10.0.0.5"],
        [1],
        ["*.github.com"],
        [f"h{index}.example.org" for index in range(17)],
    ],
)
def test_ansible_git_allow_list_precheck_rejects_invalid_host_or_port_entries(tmp_path, hosts):
    assert _execute_git_allow_list(tmp_path, {"palimpsest_git_allowed_hosts": hosts})["ok"] is False


def test_reader_provisioning_preserves_return_shape_and_verified_least_privilege():
    tasks = yaml.safe_load(keystone_text)
    identity = next(task for task in tasks if task.get("register") == "palimpsest_reader_identity")
    assignment = next(task for task in tasks if "validator system reader" in task["name"])
    identity_args = identity.get("openstack.cloud.identity_user", identity.get("kolla_toolbox", {}).get("module_args"))
    assignment_args = assignment.get(
        "openstack.cloud.role_assignment", assignment.get("kolla_toolbox", {}).get("module_args")
    )
    assert identity_args is not None and assignment_args is not None
    assert identity["no_log"] is True and assignment["no_log"] is True
    assert identity_args["name"] == "{{ palimpsest_reader_user }}"
    assert assignment_args["user"] == "{{ palimpsest_reader_identity.user.id }}"
    assert assignment_args["role"] == "reader"
    assert assignment_args["system"] == "all"
    assert "project" not in assignment_args
    for args in (identity_args, assignment_args):
        assert args["auth"] == "{{ openstack_auth }}"
        assert args["cloud"] == "{{ openstack_auth_cloud | default(omit) }}"
        assert args["interface"] == "{{ openstack_interface | default('internal') }}"
        assert args["validate_certs"] == "{{ not (openstack_insecure | default(false) | bool) }}"


def test_database_admin_and_proxy_user_follow_kolla_shard_contract():
    assert defaults_yaml["palimpsest_database_shard_id"] == "{{ mariadb_default_database_shard_id | int }}"
    assert defaults_yaml["palimpsest_database_admin_user"] == (
        "{% if enable_proxysql | bool %}root_shard_{{ palimpsest_database_shard_id }}{% else %}{{ database_user }}{% endif %}"
    )
    assert defaults_yaml["palimpsest_database_shard"] == {
        "users": [
            {
                "user": "{{ palimpsest_database_user }}",
                "password": "{{ palimpsest_database_password }}",
                "shard_id": "{{ palimpsest_database_shard_id }}",
            }
        ]
    }
    tasks = yaml.safe_load(database_preconditions_text)
    database_tasks = [task for task in tasks if task["name"].startswith("DB |")]
    assert len(database_tasks) == 2
    assert all("not use_preconfigured_databases | bool" in task["when"] for task in database_tasks)
    assert all(
        task["kolla_toolbox"]["module_args"]["login_user"] == "{{ palimpsest_database_admin_user }}"
        for task in database_tasks
    )

    assert "project_name: palimpsest" in loadbalancer_text
