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
import runpy
import subprocess
from pathlib import Path
from types import SimpleNamespace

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


def test_task_keywords_are_not_nested_under_module_arguments():
    # A task keyword indented under a module (e.g. `vars:` inside `assert:`) is
    # passed as a module argument. Current ansible-core rejects it at run time,
    # which made native_offline fail before any check ran.
    task_keywords = {
        "any_errors_fatal",
        "become",
        "become_user",
        "changed_when",
        "check_mode",
        "delegate_facts",
        "delegate_to",
        "diff",
        "environment",
        "failed_when",
        "ignore_errors",
        "loop",
        "loop_control",
        "no_log",
        "notify",
        "register",
        "retries",
        "run_once",
        "tags",
        "until",
        "vars",
        "when",
    }
    task_lists = {"block", "rescue", "always", "tasks", "pre_tasks", "post_tasks", "handlers"}

    def nested(tasks):
        for task in tasks or []:
            if not isinstance(task, dict):
                continue
            for key, value in task.items():
                if key in task_lists:
                    yield from nested(value)
                elif key not in task_keywords and isinstance(value, dict) and task_keywords & value.keys():
                    yield task.get("name"), key, sorted(task_keywords & value.keys())

    found = []
    for path in sorted((REPO_ROOT / "deploy" / "kolla" / "ansible").rglob("*.yml")):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if isinstance(document, list):
            found += [(path.relative_to(REPO_ROOT).as_posix(), *hit) for hit in nested(document)]
    assert found == []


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


def test_oci_root_carriers_reach_the_api_as_json_and_default_to_off():
    defaults = yaml.safe_load(defaults_text)
    environment = defaults["palimpsest_hub_api_service"]["environment"]
    assert defaults["palimpsest_instance_oci_root_carriers"] == {}
    assert environment["PALIMPSEST_HUB_INSTANCE_OCI_ROOT_CARRIERS"] == (
        "{{ palimpsest_instance_oci_root_carriers | to_json }}"
    )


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
    assert defaults_yaml["palimpsest_database_runtime_privileges"].split(",") == [
        "SELECT",
        "INSERT",
        "UPDATE",
        "DELETE",
    ]
    assert "palimpsest_database_bootstrap_password" in defaults_yaml["palimpsest_database_proxy_builtin_users"]
    assert "palimpsest_database_bootstrap_url" in bootstrap_text
    assert "palimpsest_native" not in bootstrap_text
    tasks = yaml.safe_load(database_preconditions_text)
    database_tasks = [task for task in tasks if task["name"].startswith("DB |")]
    assert len(database_tasks) == 3
    assert "not use_preconfigured_databases | bool" in database_tasks[0]["when"]
    # Accounts follow their own switch so a preconfigured database can still have Kolla-managed logins.
    assert defaults_yaml["palimpsest_database_manage_accounts"] == "{{ not (use_preconfigured_databases | bool) }}"
    assert all("palimpsest_database_manage_accounts | bool" in task["when"] for task in database_tasks[1:])
    assert all(
        task["kolla_toolbox"]["module_args"]["login_user"] == "{{ palimpsest_database_admin_user }}"
        for task in database_tasks
    )

    assert "project_name: palimpsest" in loadbalancer_text


def test_db_accounts_action_sets_mariadb_then_running_proxysql_credentials():
    guard, mariadb, render, read, rows, runtime = _native_task("db_accounts")
    checks = guard["ansible.builtin.assert"]["that"]
    assert "palimpsest_database_manage_accounts | bool" in checks
    assert "groups['palimpsest'] | first in ansible_play_batch" in checks
    assert any("difference(ansible_play_batch)" in check for check in checks)
    assert guard["any_errors_fatal"] is True
    # MariaDB changes first and any failure there stops every frontend change.
    assert mariadb["any_errors_fatal"] is True
    assert [task.get("ansible.builtin.include_tasks") for task in mariadb["block"]][1] == "preconditions_db.yml"
    applied = "hostvars[groups['palimpsest'] | first].palimpsest_db_accounts_mariadb_applied | default(false) | bool"
    for task in (render, read, rows, runtime):
        assert applied in task["when"]
    assert render["ansible.builtin.include_tasks"] == "native_proxysql.yml"
    assert rows["any_errors_fatal"] is True and "db_accounts_proxy_rows" in rows["ansible.builtin.assert"]["that"][0]
    queries = runtime["kolla_toolbox"]["module_args"]["query"]
    assert queries[-2:] == ["LOAD MYSQL USERS TO RUNTIME", "SAVE MYSQL USERS TO DISK"]
    assert all("%(" in query for query in queries[:2])
    assert read["no_log"] is True and runtime["no_log"] is True
    accounts = [task for task in yaml.safe_load(database_preconditions_text) if "mysql_user" in str(task)]
    assert all(task["no_log"] is True for task in accounts)
    # Behind ProxySQL only db_accounts rotates an existing password, so the running frontend never goes stale.
    assert all(
        task["kolla_toolbox"]["module_args"]["update_password"]
        == "{{ 'always' if kolla_action | default('deploy') == 'db_accounts' or not (enable_proxysql | bool) "
        "else 'on_create' }}"
        for task in accounts
    )
    assert "db_accounts" in (ROLE_DIR / "tasks" / "main.yml").read_text(encoding="utf-8")


def _native_task(name):
    return yaml.safe_load((ROLE_DIR / "tasks" / f"{name}.yml").read_text())


def _custody_checker():
    return runpy.run_path(str(ROLE_DIR / "files" / "native_custody.py"))


def test_native_ansible_mounts_proxy_accounts_and_offline_guard(tmp_path):
    guard = _native_task("native_offline_guard")[0]
    guard["register"] = "guard"
    guard["ignore_errors"] = True
    service = defaults_yaml["palimpsest_hub_api_service"]
    volumes = {"api": service["volumes"]}
    volumes["export"] = defaults_yaml["palimpsest_hub_worker_service"]["volumes"]
    volumes["build"] = defaults_yaml["palimpsest_hub_build_worker_service"]["volumes"]
    context = {
        **defaults_yaml,
        "palimpsest_config_dir": "/etc/kolla/palimpsest",
        "palimpsest_publication_manila_root": "/mnt/manila",
        "palimpsest_publication_manila_host_path": "/srv/publication",
        "palimpsest_native_secrets_host_path": "/srv/native-secrets",
        "palimpsest_native_evidence_host_path": "/srv/native-evidence",
        "palimpsest_native_operator_host_path": "/srv/legacy",
        "palimpsest_hub_storage_mode": "shared",
        "palimpsest_hub_shared_path": "/srv/general-cas",
        "palimpsest_native_db_proxy_users_enabled": True,
        "enable_proxysql": True,
        "mariadb_default_database_shard_id": 7,
        "palimpsest_database_password": "general-secret",
        "palimpsest_database_bootstrap_password": "bootstrap-secret",
        "palimpsest_native_db_password": 'native-secret-"quote"',
        "palimpsest_native_db_admin_password": "admin-secret",
        "palimpsest_native_db_inspector_password": "inspector-secret",
        "palimpsest_database_admin_password": "ddl-secret",
        "palimpsest_native_db_operator_users": [
            {"user": "palimpsest_native_op_alice", "password": "alice-secret"},
            {"user": "palimpsest_native_op_bob", "password": "bob-secret"},
        ],
        "palimpsest_database_address": "galera.internal",
        "palimpsest_database_port": 3306,
        "palimpsest_native_profiles": {"cpu": {"enabled": False}},
        "palimpsest_native_credentials_generation": {"cpu": "generation-1"},
        "palimpsest_native_journal_key": {"active": "42" * 32},
        "test_volumes": volumes,
    }
    templates = ROLE_DIR / "templates"
    assert_offline_guard = {
        "ansible.builtin.assert": {"that": ["(guard is failed) == (palimpsest_native_sql_enabled | bool)"]}
    }
    manifest = next(
        task for task in _native_task("native_api_material") if "exact nonsecret file manifest" in task["name"]
    )
    grant_guard = next(task for task in _native_task("native_database") if "Reject inherited" in task["name"])
    operator = "`palimpsest_native_op_alice`@`%`"
    usage = f"GRANT USAGE ON *.* TO {operator} IDENTIFIED BY PASSWORD 'fixture-hash' REQUIRE SSL"
    role = f"GRANT `palimpsest_native_operator` TO {operator}"
    default_role = f"SET DEFAULT ROLE `palimpsest_native_operator` FOR {operator}"
    checks = [
        ([usage, role, default_role], True),
        ([usage, role, default_role.replace("`palimpsest_native_operator`", "NONE")], False),
        ([usage, role], False),
        ([usage, default_role], False),
        ([usage, role + " WITH ADMIN OPTION", default_role], False),
        ([usage, role, default_role.replace("op_alice", "op_bob")], False),
        ([usage, role, default_role, f"GRANT `extra_role` TO {operator}"], False),
        ([usage, role, default_role, f"GRANT SELECT ON palimpsest_native.instances TO {operator}"], False),
    ]
    exact_grant_checks = []
    for grants, expected in checks:
        fixture = {
            "native_db_account": {"user": "palimpsest_native_op_alice"},
            "query_result": [
                [{"account_host": "%", "tls": "ANY", "locked": "false"}],
                [{"Grants": statement} for statement in grants],
            ],
        }
        expects_success = f"(operator_grant_guard is succeeded) == {str(expected).lower()}"
        exact_grant_checks.extend(
            [
                {"ansible.builtin.set_fact": {"native_database_accounts": {"results": [fixture]}}},
                {**grant_guard, "register": "operator_grant_guard", "ignore_errors": True},
                {"ansible.builtin.assert": {"that": [expects_success]}},
            ]
        )
    capture = {
        "ansible.builtin.copy": {
            "dest": str(tmp_path / "{{ 'enabled' if palimpsest_native_sql_enabled else 'disabled' }}.json"),
            "mode": "0600",
            "content": (
                "{{ {'volumes': test_volumes, 'env': rendered_env, 'proxy': "
                "lookup('template', proxy_users) | from_yaml, 'rules': lookup('template', proxy_rules) | from_yaml, "
                "'op_users': lookup('template', proxy_users, template_vars=operator_template_vars) | from_yaml, "
                "'op_rules': lookup('template', proxy_rules, template_vars=operator_template_vars) | from_yaml, "
                "'connection': lookup('template', connection_template) | from_json, 'files': native_api_files} | to_json }}"
            ),
        },
        "vars": {
            "operator_template_vars": {"native_proxy_operator_only": True},
            "rendered_env": {key: value for key, value in service["environment"].items() if "_NATIVE_" in key},
            "connection_template": str(templates / "native_connection.conf.j2"),
            "proxy_users": str(templates / "native-proxysql-users.yml.j2"),
            "proxy_rules": str(templates / "native-proxysql-rules.yml.j2"),
        },
        "no_log": True,
    }
    playbook = tmp_path / "play.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "palimpsest",
                    "gather_facts": False,
                    "vars": {**context, "palimpsest_native_sql_enabled": enabled},
                    "tasks": [guard, assert_offline_guard, manifest, capture]
                    + (_native_task("native_operator_users") + exact_grant_checks if enabled else []),
                }
                for enabled in (False, True)
            ]
        )
    )
    inventory = tmp_path / "inventory"
    inventory.write_text("[palimpsest]\ncontroller1 ansible_connection=local\n")
    result = subprocess.run(
        ["ansible-playbook", "-i", str(inventory), str(playbook)],
        env={
            **os.environ,
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "ansible-local"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "ansible-remote"),
            "ANSIBLE_NOCOLOR": "1",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    disabled = json.loads((tmp_path / "disabled.json").read_text())
    enabled = json.loads((tmp_path / "enabled.json").read_text())
    assert disabled["env"]["PALIMPSEST_HUB_NATIVE_SQL_ENABLED"] == "false"
    assert json.loads(disabled["env"]["PALIMPSEST_HUB_NATIVE_PROFILES"]) == {}
    assert enabled["env"]["PALIMPSEST_HUB_NATIVE_SQL_ENABLED"] == "true"
    assert set(enabled["volumes"]["api"]) - set(disabled["volumes"]["api"]) == {
        "/srv/native-secrets:/run/palimpsest/native-secrets:ro",
        "/srv/native-evidence:/var/lib/palimpsest/native-evidence:rw",
    }
    for service_name in ("export", "build"):
        assert all(
            "/srv/native-" not in item and "/srv/legacy" not in item for item in enabled["volumes"][service_name]
        )
    assert "/srv/legacy" not in json.dumps(enabled["volumes"])
    native_accounts = [
        row for row in enabled["proxy"]["mysql_users"] if row["username"].startswith("palimpsest_native")
    ]
    assert [(row["username"], row["default_hostgroup"], row["use_ssl"]) for row in native_accounts] == [
        ("palimpsest_native_api", 70, 1),
        ("palimpsest_native_admin", 70, 1),
        ("palimpsest_native_inspector", 70, 1),
    ]
    operator_accounts = enabled["op_users"]["mysql_users"]
    assert [(row["username"], row["default_hostgroup"], row["use_ssl"]) for row in operator_accounts] == [
        ("palimpsest_native_op_alice", 70, 1),
        ("palimpsest_native_op_bob", 70, 1),
    ]
    assert {route["username"] for route in enabled["rules"]["mysql_query_rules"]} == {
        row["username"] for row in native_accounts
    }
    assert len({row["password"] for row in native_accounts}) == len(native_accounts)
    assert all(route["destination_hostgroup"] == 70 for route in enabled["rules"]["mysql_query_rules"])
    assert {route["username"] for route in enabled["op_rules"]["mysql_query_rules"]} == {
        row["username"] for row in operator_accounts
    }
    assert all(route["destination_hostgroup"] == 70 for route in enabled["op_rules"]["mysql_query_rules"])
    assert set(enabled["files"]) == {
        "sql/connection.conf",
        "sql/ca.pem",
        "evidence/mount.json",
        "journal/active.key",
        "profiles/cpu/generation-1/issuer.keyring",
        "profiles/cpu/generation-1/ceph.conf",
        "profiles/cpu/generation-1/worker-ssh.key",
        "profiles/cpu/generation-1/ca.key",
        "profiles/cpu/generation-1/ca.pem",
    }
    assert enabled["connection"] == {
        "host": "galera.internal",
        "port": 3306,
        "user": "palimpsest_native_api",
        "database": "palimpsest_native",
        "password": 'native-secret-"quote"',
        "ssl_ca": "/run/palimpsest/native-secrets/sql/ca.pem",
    }
    assert "-secret" not in json.dumps(enabled["env"])
    assert "-secret" not in result.stdout + result.stderr


def test_native_credential_copies_are_private_and_preparer_cannot_read_api_inputs():
    for stem, owner in (("native_api_profile", "1000"), ("native_prepare_profile", "root")):
        task = next(task for task in _native_task(stem) if "ansible.builtin.copy" in task)
        assert task["no_log"] is True and task["diff"] is False
        args = task["ansible.builtin.copy"]
        assert (args["mode"], args["owner"], args["group"], args["follow"]) == ("0600", owner, owner, False)
        files = next(iter(task["vars"].values()))
        assert set(files) == (
            {"ca.key", "ca.pem", "ceph.conf", "issuer.keyring", "worker-ssh.key"}
            if owner == "1000"
            else {"ca.pem", "server.key", "server.pem"}
        )
    preparer_guard = _native_task("native_prepare_material")[0]["ansible.builtin.assert"]["that"]
    assert "palimpsest_native_ca_key is undefined" in preparer_guard
    assert "palimpsest_native_db_password is undefined" in preparer_guard


@pytest.mark.parametrize(("state", "native_enabled"), [("running", False), ("paused", False), ("exited", True)])
def test_native_offline_checker_refuses_running_or_enabled_containers(monkeypatch, state, native_enabled):
    checker = _custody_checker()
    probe = checker["docker_state"]
    monkeypatch.setitem(
        probe.__globals__,
        "receipt",
        lambda *_: {"controllers": ["controller1"], "legacy_writers_excluded": True, "maintenance_barrier": True},
    )
    results = iter(
        [
            b"[]",
            json.dumps(
                {"ID": "synthetic", "Names": "palimpsest_hub_api", "Image": "test", "Labels": "", "State": state}
            ).encode(),
            json.dumps([f"PALIMPSEST_HUB_NATIVE_SQL_ENABLED={str(native_enabled).lower()}"]).encode(),
        ]
    )
    monkeypatch.setitem(probe.__globals__, "run", lambda _: next(results))
    with pytest.raises(checker["Refusal"], match="not stopped|still carries enabled"):
        probe({"operation": "offline", "receipt": "", "sha256": "", "controllers": ["controller1"], "container": "api"})


def test_native_spool_rejects_overlap_mode_owner_and_missing_encryption(monkeypatch):
    checker = _custody_checker()
    with pytest.raises(checker["Refusal"], match="overlap"):
        checker["disjoint"]("/srv/native-evidence", ["/srv"])
    for mode, uid in ((0o100644, 1000), (0o100600, 0)):
        with pytest.raises(checker["Refusal"], match="mode 0600"):
            checker["check_file"](SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=1000, st_nlink=1), 1000, 1000)
    probe = checker["storage"]
    monkeypatch.setitem(
        probe.__globals__, "read_mounts", lambda: [("0:1", "/", "/srv/evidence", "/dev/dm-1", "ext4", "rw")]
    )
    with pytest.raises(checker["Refusal"], match="unsafe native path"):
        probe(
            {
                "path": "/srv/evidence",
                "excluded": [],
                "source": "/dev/dm-1",
                "root": "/",
                "receipt": "",
                "sha256": "",
            }
        )


def test_native_stage_refuses_rotation_with_open_work(monkeypatch):
    checker = _custody_checker()
    probe = checker["docker_state"]
    monkeypatch.setitem(probe.__globals__, "run", lambda _: b"[]")
    monkeypatch.setitem(
        probe.__globals__,
        "receipt",
        lambda *_: {"controllers": ["controller1"], "legacy_writers_excluded": True, "maintenance_barrier": True},
    )
    with pytest.raises(checker["Refusal"], match="retained, held or unsettled"):
        probe({"operation": "stage", "receipt": "", "sha256": "", "controllers": ["controller1"], "container": "api"})


@pytest.mark.parametrize("required", [True, False])
def test_native_spool_unit_check_reads_systemd_quoted_escaped_names(monkeypatch, required):
    checker = _custody_checker()
    probe = checker["verify_mount_unit"]
    unit = "srv-palimpsest-native\\x2devidence.mount"
    # Observed systemd output: names with escapes are quoted and their backslash doubled.
    quoted = b'"srv-palimpsest-native\\\\x2devidence.mount"' if required else b"srv-palimpsest-hub.mount"

    def run(command):
        if command[0] == "systemd-escape":
            return unit.encode() + b"\n"
        if command[2] == unit:
            return b"/srv/palimpsest/native-evidence\n"
        return b"sysinit.target " + quoted + b" system.slice docker.socket\n"

    monkeypatch.setitem(probe.__globals__, "run", run)
    if required:
        probe("/srv/palimpsest/native-evidence")
    else:
        with pytest.raises(checker["Refusal"], match="Docker must require"):
            probe("/srv/palimpsest/native-evidence")


@pytest.mark.parametrize("valid_until", [b"Jan 02 00:00:00 2026 GMT", b"Feb 20 00:00:00 2026 GMT"])
def test_native_ca_rejects_near_expiry_and_overlong_lifetime(monkeypatch, valid_until):
    checker = _custody_checker()
    probe = checker["verify_certificates"]
    now = checker["ssl"].cert_time_to_seconds("Jan 01 00:00:00 2026 GMT")
    monkeypatch.setitem(probe.__globals__, "time", SimpleNamespace(time=lambda: now))
    monkeypatch.setitem(
        probe.__globals__,
        "run",
        lambda _: b"notBefore=Dec 31 00:00:00 2025 GMT\nnotAfter=" + valid_until,
    )
    with pytest.raises(checker["Refusal"], match="validity bounds"):
        probe({"path": "/synthetic", "preparer": False})


def test_native_spool_probe_leaves_existing_receipts_across_reopen(tmp_path, monkeypatch):
    checker = _custody_checker()
    probe = checker["probe_write"]
    monkeypatch.setitem(probe.__globals__, "API_UID", os.geteuid())
    monkeypatch.setitem(probe.__globals__, "API_GID", os.getegid())
    original = tmp_path / "response.json"
    original.write_bytes(b'{"resource_id":"synthetic"}')
    for _ in range(2):
        fd = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            probe(fd)
        finally:
            os.close(fd)
        assert list(tmp_path.iterdir()) == [original]
        assert original.read_bytes() == b'{"resource_id":"synthetic"}'


def test_native_drain_observation_reports_barrier_and_local_observation_time(monkeypatch, capsys):
    checker = _custody_checker()
    probe = checker["docker_state"]
    monkeypatch.setitem(probe.__globals__, "run", lambda command: b"[]" if "info" in command else b"")
    monkeypatch.setitem(probe.__globals__, "time", SimpleNamespace(time=lambda: 17))
    monkeypatch.setitem(
        probe.__globals__,
        "receipt",
        lambda *_: {"controllers": ["controller1"], "legacy_writers_excluded": True, "maintenance_barrier": True},
    )
    digest = "f" * 64
    probe({"operation": "offline", "receipt": "", "sha256": digest, "controllers": ["controller1"], "container": "api"})
    assert json.loads(capsys.readouterr().out) == {"barrier_sha256": digest, "observed_unix": 17}


def _run_native_role_play(tmp_path, variables, tasks):
    play = tmp_path / "play.yml"
    play.write_text(yaml.safe_dump([{"hosts": "frontend", "gather_facts": False, "vars": variables, "tasks": tasks}]))
    inventory = tmp_path / "inventory"
    inventory.write_text("[palimpsest]\ncontroller\n[loadbalancer]\nfrontend\n")
    return subprocess.run(
        ["ansible-playbook", "-i", str(inventory), "-c", "local", str(play)],
        env={
            **os.environ,
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "ansible-local"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "ansible-remote"),
            "ANSIBLE_NOCOLOR": "1",
        },
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_native_operator_role_validates_mariadb_show_grants(tmp_path):
    assertion = _native_task("native_operator_role")[1]
    output_dir = os.environ.get("PALIMPSEST_TEST_OPERATOR_ROLE_GRANTS")
    if output_dir:
        allowed = (Path(output_dir) / "exact.tsv").read_text().splitlines()
        drifted = (Path(output_dir) / "inherited.tsv").read_text().splitlines()
    else:
        role = "`palimpsest_native_operator`"
        allowed = [f"GRANT USAGE ON *.* TO {role}"] + [
            f"GRANT EXECUTE ON PROCEDURE `palimpsest_native`.`palimpsest_native_{name}` TO {role}"
            for name in (
                "reconcile_hold",
                "rotate_journal_key",
                "authorize_cleanup",
                "preparation_evidence",
                "rotate_preparation",
                "bind_manifest",
            )
        ]
        assert sorted(allowed) == sorted(assertion["vars"]["expected_operator_grants"])
        drifted = [*allowed, f"GRANT `fixture_extra_role` TO {role}"]
    cases = [
        (allowed, True),
        (drifted, False),
        (allowed[:-1], False),
        ([*allowed[:-1], allowed[-1] + " WITH GRANT OPTION"], False),
        ([*allowed[:-1], allowed[-1].replace("`palimpsest_native`", "`other_schema`")], False),
        ([grant.replace("authorize_cleanup", "unknown") for grant in allowed], False),
        ([], False),
    ]
    tasks = []
    for grants, expected in cases:
        readback = {"query_result": [[{"Grants": grant} for grant in grants]]}
        condition = f"(role_guard is succeeded) == {str(expected).lower()}"
        tasks.extend(
            [
                {"ansible.builtin.set_fact": {"native_operator_role_readback": readback}},
                {**assertion, "register": "role_guard", "ignore_errors": True},
                {"ansible.builtin.assert": {"that": [condition]}},
            ]
        )
    result = _run_native_role_play(tmp_path, {}, tasks)
    assert result.returncode == 0, result.stdout + result.stderr


def test_native_operator_frontend_refuses_divergent_or_unpublished_rosters(tmp_path):
    tasks = _native_task("native_proxy_operator_files")
    gate, stat_task, drift, publish = tasks
    roster = [{"user": "palimpsest_native_op_alice", "password": "fixture-alice"}]
    other_roster = [{"user": "palimpsest_native_op_bob", "password": "fixture-bob"}]
    variables = {
        **defaults_yaml,
        "palimpsest_native_db_operator_users": other_roster,
        "palimpsest_native_db_proxy_users_enabled": True,
        "mariadb_default_database_shard_id": 7,
        "palimpsest_database_password": "fixture-db",
        "palimpsest_database_bootstrap_password": "fixture-bootstrap",
        "palimpsest_native_db_password": "fixture-native",
        "palimpsest_native_db_admin_password": "fixture-admin",
        "palimpsest_native_db_inspector_password": "fixture-inspect",
        "node_config_directory": str(tmp_path),
        "native_proxy_files": [{"src": str(ROLE_DIR / "templates" / "native-proxysql-users.yml.j2"), "dest": "users"}],
    }
    (tmp_path / "proxysql" / "users").mkdir(parents=True)
    proof = {
        "ansible.builtin.set_fact": {
            "native_proxy_verified_operators": {"enabled": True, "shard": 7, "roster": roster}
        },
        "delegate_to": "controller",
        "delegate_facts": True,
        "no_log": True,
    }
    gate = {**gate, "vars": {**gate["vars"], "native_proxy_offline": True}}
    assert_failure = {"ansible.builtin.assert": {"that": ["native_proxy_drift is failed"]}}
    result = _run_native_role_play(
        tmp_path,
        variables,
        [
            proof,
            {**gate, "register": "roster_guard", "any_errors_fatal": False, "ignore_errors": True},
            {"ansible.builtin.assert": {"that": ["roster_guard is failed"]}},
            {**stat_task, "become": False},
            {**drift, "become": False, "ignore_errors": True},
            assert_failure,
            {"ansible.builtin.set_fact": {"palimpsest_native_db_operator_users": roster}},
            gate,
            {**publish, "vars": {**publish["vars"], "native_proxy_offline": True}, "become": False},
            {**stat_task, "become": False},
            {**drift, "become": False},
            {"ansible.builtin.set_fact": {"palimpsest_native_db_operator_users": other_roster}},
            {**stat_task, "become": False},
            {**drift, "become": False, "ignore_errors": True},
            assert_failure,
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    config = tmp_path / "proxysql" / "users" / "palimpsest-native-operators.yaml"
    assert [row["username"] for row in yaml.safe_load(config.read_text())["mysql_users"]] == [roster[0]["user"]]


@pytest.mark.parametrize(
    ("enabled", "operator_names", "legacy_override"),
    [(True, ["bob", "alice"], False), (False, ["alice"], False), (True, [], False), (True, ["alice"], True)],
)
def test_native_operator_render_ignores_generic_shard_override(tmp_path, enabled, operator_names, legacy_override):
    roster = [{"user": f"palimpsest_native_op_{name}", "password": f"approved-{name}"} for name in operator_names]
    generic_routes = [
        {"user": name, "shard_id": shard}
        for name, shard in (
            ("custom_hub", 11),
            ("palimpsest_bootstrap", 99),
            ("palimpsest_native_api", 99),
            ("palimpsest_native_op_alice", 99),
            ("palimpsest_native_op_extra", 99),
        )
    ]
    variables = {
        **defaults_yaml,
        "palimpsest_native_db_operator_users": roster,
        "palimpsest_native_db_proxy_users_enabled": enabled,
        "palimpsest_native_db_password": "api-fixture",
        "palimpsest_native_db_admin_password": "admin-fixture",
        "palimpsest_native_db_inspector_password": "inspector-fixture",
        # A stale service row must not disagree with the canonical writer rule.
        "palimpsest_native_db_proxy_users": [
            {**entry, "shard_id": 99} for entry in defaults_yaml["palimpsest_native_db_proxy_users"]
        ],
        "palimpsest_database_shard_id": 7,
        "palimpsest_database_password": "general-fixture",
        "palimpsest_database_bootstrap_password": "bootstrap-fixture",
        "palimpsest_database_shard": (
            {"users": [{"user": "palimpsest_kolla", "shard_id": 0, "password": "legacy-fixture"}]}
            if legacy_override
            else {
                "users": [{**route, "password": "generic-fixture"} for route in generic_routes],
                "rules": [
                    *generic_routes,
                    {"schema": "palimpsest_kolla", "shard_id": 99},
                    {"schema": "palimpsest_native", "shard_id": 99},
                    {"schema": "custom_database", "shard_id": 12},
                ],
            }
        ),
    }
    tasks = [
        {
            "ansible.builtin.template": {
                "src": str(ROLE_DIR / "templates" / f"native-proxysql-{kind}.yml.j2"),
                "dest": str(tmp_path / f"{kind}-{operator_only}.yml"),
                "mode": "0600",
            },
            "vars": {"native_proxy_operator_only": operator_only},
            "no_log": True,
            "diff": False,
        }
        for kind in ("users", "rules")
        for operator_only in (False, True)
    ]
    result = _run_native_role_play(tmp_path, variables, tasks)
    assert result.returncode == 0, result.stdout + result.stderr
    approved = sorted(roster, key=lambda entry: entry["user"]) if enabled else []
    users = yaml.safe_load((tmp_path / "users-True.yml").read_text())["mysql_users"]
    routes = yaml.safe_load((tmp_path / "rules-True.yml").read_text())["mysql_query_rules"]
    assert users == [
        {
            "username": row["user"],
            "password": row["password"],
            "default_hostgroup": 70,
            "transaction_persistent": 1,
            "active": 1,
            "use_ssl": 1,
        }
        for row in approved
    ]
    assert routes == [
        {"username": row["user"], "destination_hostgroup": 70, "apply": 1, "active": 1} for row in approved
    ]
    ordinary_users = yaml.safe_load((tmp_path / "users-False.yml").read_text())["mysql_users"]
    expected_users = [
        ("palimpsest_kolla", "general-fixture", 70, None),
        ("palimpsest_bootstrap", "bootstrap-fixture", 70, None),
    ]
    native_names = ["palimpsest_native_api", "palimpsest_native_admin", "palimpsest_native_inspector"]
    if enabled:
        expected_users += [
            (name, password, 70, 1)
            for name, password in zip(native_names, ("api-fixture", "admin-fixture", "inspector-fixture"), strict=True)
        ]
    if not legacy_override:
        expected_users.append(("custom_hub", "generic-fixture", 110, None))
    assert [
        (row["username"], row["password"], row["default_hostgroup"], row.get("use_ssl")) for row in ordinary_users
    ] == expected_users
    ordinary_routes = yaml.safe_load((tmp_path / "rules-False.yml").read_text())["mysql_query_rules"]
    expected_routes = [("username", name, 70) for name in native_names] if enabled else []
    if not legacy_override:
        expected_routes += [("username", "custom_hub", 110), ("schemaname", "custom_database", 120)]
    assert [
        (key, row[key], row["destination_hostgroup"])
        for row in ordinary_routes
        for key in ("username", "schemaname")
        if key in row
    ] == expected_routes
