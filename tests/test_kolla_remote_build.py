"""Exercise real Ansible selection/rendering; replace only external mutations.

The capture module records fully templated Docker arguments. It does not prove
container execution, image builds, remote infrastructure or a live Keystone flow.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ROLE = ROOT / "deploy/kolla/ansible/roles/palimpsest"
KEY = "test-only-build-admission-key-" + "a" * 40
SPEC = importlib.util.spec_from_file_location(
    "build_autoscale_globals", ROOT / "deploy/kolla/operator/build_autoscale.py"
)
scaler = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(scaler)


def _scaler_globals(mode, **override):
    """The variables the role really receives, from the scaler's own generator."""
    return yaml.safe_load(scaler.globals_text(mode, scaler.DEFAULTS[mode])) | override


CAPTURE_MODULE = """#!/usr/bin/python
import json
from pathlib import Path
from ansible.module_utils.basic import AnsibleModule

def main():
    module = AnsibleModule(argument_spec={
        "arguments": {"type": "dict", "required": True},
        "destination": {"type": "str", "required": True},
        "source_sha": {"type": "str", "required": True},
        "kind": {"type": "str", "required": True},
    })
    params = module.params
    Path(params["destination"]).write_text(json.dumps({
        "kind": params["kind"], "arguments": params["arguments"]
    }))
    args = params["arguments"]
    order = Path(params["destination"]).parents[1] / "order"
    if args.get("name") == "palimpsest_hub_build_worker" and order.exists():
        lines = order.read_text().splitlines()
        order.write_text("\\n".join([*lines, "container"]) + "\\n")
        if "fail" in lines:
            module.fail_json(msg="image pull failed")
    # Model immutable source checkout command results, not a real checkout.
    command = args.get("cmd", "")
    stdout = params["source_sha"] if "rev-parse HEAD" in command else ""
    module.exit_json(changed=False, stdout=stdout, rc=0, status=0)

if __name__ == "__main__":
    main()
"""


def _flat(tasks):
    for task in tasks:
        yield task
        for part in ("block", "rescue", "always"):
            yield from _flat(task.get(part, []))


def _run_lifecycle(
    tmp_path, actions, variables, *, hosts=None, expect_success=True, environment=None, role=ROLE, late_hold=None
):
    hosts = hosts or {"worker1": ["palimpsest-build-worker"]}
    library = tmp_path / "library"
    library.mkdir()
    (library / "palimpsest_capture.py").write_text(CAPTURE_MODULE)
    filters = tmp_path / "filter_plugins"
    filters.mkdir()
    (filters / "kolla.py").write_text(
        "class FilterModule:\n"
        "    def filters(self):\n"
        "        return {'kolla_address': lambda network, host: '127.0.0.1'}\n"
    )
    task_dir = tmp_path / "tasks"
    task_dir.mkdir()
    captures = tmp_path / "captures"
    captures.mkdir()
    # A nested role loop deliberately resolves project_services if entered.
    # Worker-only/API-disabled hosts must skip the dynamic role include first.
    nested_role = tmp_path / "roles/loadbalancer-config/tasks"
    nested_role.mkdir(parents=True)
    (nested_role / "main.yml").write_text(
        yaml.safe_dump(
            [
                {
                    "name": "Model stock HAProxy service loop",
                    "ansible.builtin.debug": {"msg": "{{ item.key }}"},
                    "with_dict": "{{ project_services }}",
                }
            ]
        )
    )
    for path in (role / "tasks").glob("*.yml"):
        tasks = yaml.safe_load(path.read_text()) or []
        outer = {id(task) for task in tasks}
        for number, task in enumerate(_flat(tasks)):
            for filesystem_module in ("ansible.builtin.file", "ansible.builtin.copy", "ansible.builtin.template"):
                if filesystem_module in task:
                    # Ownership is checked statically; local tests never require root.
                    task[filesystem_module].pop("owner", None)
                    task[filesystem_module].pop("group", None)

            task.pop("become", None)
            if "ansible.builtin.template" in task:
                source = task["ansible.builtin.template"]["src"]
                task["ansible.builtin.template"]["src"] = str(role / "templates" / source)
            for module in (
                "community.docker.docker_container",
                "community.docker.docker_image",
                "ansible.builtin.git",
                "ansible.builtin.command",
                "kolla_toolbox",
            ):
                if module not in task:
                    continue
                if module == "ansible.builtin.command" and id(task) not in outer:
                    # Read-only path and mount queries of the storage gate stay real.
                    continue
                args = task.pop(module)
                # Execute the actual image-ref validator; intercept Docker/git only.
                if module == "ansible.builtin.command" and (
                    "validate_image_ref.py" in str(args)
                    or (
                        "palimpsest_build_worker_guest_helper" in str(args)
                        and "GUEST_HELPER_ORDER" in (environment or {})
                    )
                ):
                    task[module] = args
                    continue
                task["palimpsest_capture"] = {
                    "arguments": args,
                    "kind": module,
                    "source_sha": "{{ palimpsest_source_version }}",
                    "destination": str(captures)
                    + "/{{ inventory_hostname }}-"
                    + path.stem
                    + f"-{number}-"
                    + "{{ item.key | default(item | default('single')) }}.json",
                }
            if "ansible.builtin.import_role" in task:
                task.pop("ansible.builtin.import_role")
                task["ansible.builtin.fail"] = {"msg": "Unexpected controller role on direct worker"}
        local_tasks = []
        for task in tasks:
            local_tasks.append(task)
            if task.get("register") == "palimpsest_build_worker_key_stat":
                # The harness cannot chown to root. Retain real type/mode/hash,
                # model only uid after the privileged production copy task.
                local_tasks.append(
                    {
                        "name": "Model production root ownership for local rendering",
                        "ansible.builtin.set_fact": {
                            "palimpsest_build_worker_key_stat": "{{ palimpsest_build_worker_key_stat | combine({'stat': palimpsest_build_worker_key_stat.stat | combine({'uid': 0})}) }}"
                        },
                        "when": task.get("when", True),
                        "no_log": True,
                    }
                )
        if late_hold and path.name == "start.yml":
            # Everything but the containers themselves is done.
            local_tasks.insert(
                -1,
                {
                    "name": "Model a resize that starts during this run",
                    "ansible.builtin.copy": {"content": late_hold, "dest": str(tmp_path / "control/hold")},
                },
            )
        (task_dir / path.name).write_text(yaml.safe_dump(local_tasks, sort_keys=False))
    inventory = {"all": {"hosts": {host: {"ansible_connection": "local"} for host in hosts}, "children": {}}}
    for host, groups in hosts.items():
        for group in groups:
            inventory["all"]["children"].setdefault(group, {"hosts": {}})["hosts"][host] = {}
    inventory_file = tmp_path / "inventory.yml"
    inventory_file.write_text(yaml.safe_dump(inventory))
    settings = {
        "openstack_release": "2026.1",
        "ansible_become": False,
        "enable_palimpsest": False,
        "enable_palimpsest_hub_build_worker": True,
        "palimpsest_build_worker_key": KEY,
        "palimpsest_build_worker_hub_origin": "https://hub.example.test",
        "palimpsest_config_dir": str(tmp_path) + "/{{ inventory_hostname }}/config",
        "palimpsest_build_worker_control_host_path": str(tmp_path / "control"),
        "palimpsest_source_dir": str(tmp_path) + "/{{ inventory_hostname }}/source",
        "role_path": str(role),
        **variables,
    }
    extra = tmp_path / "variables.json"
    extra.write_text(json.dumps(settings))
    playbook = tmp_path / "playbook.yml"
    playbook.write_text(
        yaml.safe_dump(
            [
                {
                    "hosts": "all",
                    "gather_facts": False,
                    "vars_files": [str(role / "defaults/main.yml"), str(role / "vars/main.yml")],
                    "tasks": [
                        {"ansible.builtin.include_tasks": str(task_dir / (action + ".yml"))} for action in actions
                    ],
                }
            ]
        )
    )
    result = subprocess.run(
        ["ansible-playbook", "--diff", "-i", str(inventory_file), str(playbook), "-e", "@" + str(extra)],
        capture_output=True,
        cwd=ROOT,
        text=True,
        timeout=90,
        env={
            **os.environ,
            "ANSIBLE_LIBRARY": str(library),
            "ANSIBLE_FILTER_PLUGINS": str(filters),
            "ANSIBLE_LOCAL_TEMP": str(tmp_path / "local"),
            "ANSIBLE_REMOTE_TEMP": str(tmp_path / "remote"),
            "ANSIBLE_NOCOLOR": "1",
            **(environment or {}),
        },
    )
    transcript = result.stdout + result.stderr
    assert KEY not in transcript, "Admission key leaked into Ansible output"
    for secret in (
        "controller-db-secret",
        "controller-bootstrap-secret",
        "controller-redis-secret",
        "controller-keystone-secret",
        "controller-reader-secret",
    ):
        assert secret not in transcript, "Control-plane credential leaked into Ansible output"
    if expect_success:
        assert result.returncode == 0, transcript
    else:
        assert result.returncode != 0, transcript
    recorded = [(path.name, json.loads(path.read_text())) for path in captures.glob("*.json")]
    return recorded, transcript


def _docker_records(records, kind="community.docker.docker_container"):
    return [(host.split("-", 1)[0], data["arguments"]) for host, data in records if data["kind"] == kind]


@pytest.mark.parametrize("release", ["2025.2", "2027.1"])
def test_container_version_label_follows_openstack_release(tmp_path, release):
    records, _ = _run_lifecycle(tmp_path, ["deploy"], {"openstack_release": release})
    containers = _docker_records(records)
    workers = [args for _, args in containers if args["name"] == "palimpsest_hub_build_worker"]
    assert workers
    assert {args["labels"]["kolla_version"] for args in workers} == {release}


@pytest.mark.parametrize("source_mode", [False, True])
def test_worker_only_lifecycle_never_templates_controller_credentials(tmp_path, source_mode):
    records, _ = _run_lifecycle(
        tmp_path,
        ["deploy", "pull", "reconfigure", "upgrade", "loadbalancer", "stop", "destroy"],
        {
            "palimpsest_source_mode": source_mode,
            "palimpsest_build_worker_etc_hosts": {"hub.example.test": "192.0.2.10"},
        },
    )
    # No DB, Redis, Keystone, reader or controller inventory variables were supplied.
    assert not (tmp_path / "control").exists(), "an unmanaged worker has no control directory and needs none"
    containers = _docker_records(records)
    assert containers
    assert {args["name"] for _, args in containers} == {
        "palimpsest_hub_build_worker",
        "palimpsest_build_worker_scratch_init",
    }
    initializers = [args for _, args in containers if args["name"] == "palimpsest_build_worker_scratch_init"]
    assert initializers
    for args in initializers:
        assert args["command"][:2] == ["chmod", "0700"]
        assert args["privileged"] is False
        assert args["network_mode"] == "none"
        assert args["cleanup"] is True and args["detach"] is False
        assert len(args["volumes"]) == 1
        assert args["memory_swap"] == args["memory"]
        assert 0 < float(args["cpus"]) <= 2 and 0 < int(args["pids_limit"]) <= 512
    starts = [
        args
        for _, args in containers
        if args.get("state") == "started" and args["name"] == "palimpsest_hub_build_worker"
    ]
    assert starts
    for args in starts:
        assert args["privileged"] is True
        assert args["user"] in ("0", "0:0", "root")
        # The executor fences children to the worker; Docker init keeps the worker off PID 1.
        assert args["init"] is True
        assert args["etc_hosts"] == {"hub.example.test": "192.0.2.10"}
        assert int(args["pids_limit"]) > 0
        assert float(args["cpus"]) > 0
        assert args["memory"]
        assert args["memory_swap"] == args["memory"], "Worker must not acquire unbounded swap"
        assert all(not name.startswith(("OS_", "DATABASE", "REDIS")) for name in args["env"])
        assert args["env"]["PALIMPSEST_HUB_URL"] == "https://hub.example.test"
        assert args["env"]["PALIMPSEST_HUB_BUILD_WORKER_KEY_FILE"].startswith("/")
        assert args["env"]["PALIMPSEST_HUB_BUILD_WORK_PATH"].startswith("/")
        assert 60 <= int(args["env"]["PALIMPSEST_HUB_BUILD_TIMEOUT_SECONDS"]) <= 3600
        assert int(args["env"]["PALIMPSEST_HUB_MAX_BLOB_BYTES"]) > 0
        assert int(args["env"]["PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES"]) == 4 * 1024**3
        assert all(isinstance(value, str) for value in args["env"].values())

        mounts = str(args["volumes"])
        assert "palimpsest.conf" not in mounts
        assert not any(value in mounts for value in ("/dev/kvm", "docker.sock", "libvirt", "palimpsest_hub:"))
    config_dir = tmp_path / "worker1/config"
    assert not (config_dir / "palimpsest.conf").exists()
    keyfiles = [path for path in config_dir.rglob("*") if path.is_file() and path.read_text() == KEY]
    assert len(keyfiles) == 1
    assert keyfiles[0].stat().st_mode & 0o777 == 0o600
    images = _docker_records(records, "community.docker.docker_image")
    assert images
    assert all("palimpsest-hub-build-worker" in args["name"] for _, args in images)
    if source_mode:
        assert any(args.get("build", {}).get("target") == "palimpsest-hub-build-worker" for _, args in images)


@pytest.mark.parametrize(
    "override,hosts",
    [
        ({"palimpsest_build_worker_key": ""}, None),
        ({"palimpsest_build_worker_key": None}, None),
        ({"palimpsest_build_worker_key": "too-short"}, None),
        ({"palimpsest_build_worker_key": KEY + "\n"}, None),
        ({"palimpsest_build_worker_hub_origin": "http://hub.example.test"}, None),
        ({"palimpsest_build_worker_hub_origin": "https://user:pass@hub.example.test"}, None),
        ({"palimpsest_build_worker_hub_origin": "https://hub.example.test/v1"}, None),
        ({"palimpsest_build_worker_hub_origin": "https://hub.example.test?"}, None),
        ({"palimpsest_build_worker_timeout_seconds": 0}, None),
        ({"palimpsest_build_worker_max_blob_bytes": 0}, None),
        ({"palimpsest_build_worker_cpus": 0}, None),
        ({"palimpsest_build_worker_memory": "0g"}, None),
        ({"palimpsest_build_worker_pids_limit": 0}, None),
        ({"palimpsest_build_worker_cpus": 17}, None),
        ({"palimpsest_build_worker_memory": "100g"}, None),
        ({"palimpsest_build_worker_pids_limit": 8193}, None),
        ({"palimpsest_build_worker_scratch_volume": "palimpsest_hub"}, None),
        # Each breaks one rule of the otherwise valid generated large profile.
        (_scaler_globals("large", palimpsest_image_scratch_bytes=56 * 1024**3), None),
        (_scaler_globals("large", palimpsest_build_worker_ram_tmpfs_gib=56), None),
        (_scaler_globals("large", palimpsest_build_worker_ram_tmpfs_gib=61), None),
        (_scaler_globals("large", palimpsest_build_worker_memory="64g"), None),
        (_scaler_globals("large", palimpsest_build_worker_memory="50g"), None),
        ({"palimpsest_build_worker_etc_hosts": {"hub.example.test": "not-an-address"}}, None),
        ({"palimpsest_build_worker_etc_hosts": {"Hub Example": "192.0.2.10"}}, None),
        ({"palimpsest_build_worker_etc_hosts": "hub.example.test=192.0.2.10"}, None),
        ({}, {"worker1": []}),
        ({}, {"controller1": ["palimpsest", "palimpsest-build-worker"]}),
    ],
)
def test_worker_deploy_fails_closed_before_mutation(tmp_path, override, hosts):
    records, _ = _run_lifecycle(tmp_path, ["deploy"], override, hosts=hosts, expect_success=False)
    assert not records
    assert not list(tmp_path.glob("*/config/*"))


def test_large_worker_limits_reach_the_container(tmp_path):
    limits = {"cpus": 4, "memory": "60g", "pids_limit": 8192}
    records, _ = _run_lifecycle(
        tmp_path, ["deploy"], {"palimpsest_build_worker_" + key: value for key, value in limits.items()}
    )
    assert records
    assert "60g" in json.dumps(records)


def test_disabled_worker_does_not_require_origin_or_key(tmp_path):
    records, _ = _run_lifecycle(
        tmp_path,
        ["deploy", "pull", "destroy"],
        {
            "enable_palimpsest_hub_build_worker": False,
            "palimpsest_build_worker_key": "",
            "palimpsest_build_worker_hub_origin": "",
        },
    )
    assert not records


CONTROLLER_VARIABLES = {
    "enable_palimpsest": True,
    "palimpsest_database_url": "mysql+asyncmy://hub:controller-db-secret@db/hub",
    "palimpsest_redis_url": "redis://:controller-redis-secret@redis:6379/9",
    "palimpsest_database_password": "controller-db-secret",
    "palimpsest_keystone_password": "controller-keystone-secret",
    "palimpsest_reader_password": "controller-reader-secret",
    "keystone_internal_url": "https://identity.example.test/v3",
    "default_project_domain_name": "Default",
    "default_user_domain_name": "Default",
    "openstack_region_name": "RegionOne",
}


def test_controller_and_remote_worker_render_separate_service_arguments(tmp_path):
    records, _ = _run_lifecycle(
        tmp_path,
        ["config", "start", "pull", "image_precheck"],
        CONTROLLER_VARIABLES,
        hosts={"controller1": ["palimpsest", "control"], "worker1": ["palimpsest-build-worker"]},
    )
    containers = _docker_records(records)
    assert {(host, args["name"]) for host, args in containers} == {
        ("controller1", "palimpsest_hub_api"),
        ("controller1", "palimpsest_hub_worker"),
        ("worker1", "palimpsest_hub_build_worker"),
        ("worker1", "palimpsest_build_worker_scratch_init"),
    }
    api = next(args for _, args in containers if args["name"] == "palimpsest_hub_api")
    assert api["env"]["PALIMPSEST_HUB_BUILD_WORKER_KEY"] == KEY
    assert "PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES" not in api["env"]
    worker = next(args for _, args in containers if args["name"] == "palimpsest_hub_build_worker")
    serialized = json.dumps(worker)
    assert KEY not in serialized, "Worker must receive a mounted keyfile, not a key env value"
    assert "controller-db-secret" not in serialized
    assert "controller-redis-secret" not in serialized
    assert "controller-keystone-secret" not in serialized
    assert "controller-reader-secret" not in serialized
    assert not api.get("privileged", False)
    assert "etc_hosts" not in api and "init" not in api
    # The comparison with the previous role below needs Git history; this holds in every checkout.
    scaler_only = re.compile("CAPACITY|LARGE_THRESHOLD|WORKER_STORAGE|CONTROL_PATH")
    assert not [name for name in (*api["env"], *worker["env"]) if scaler_only.search(name)]
    assert [volume.split(":", 1)[1] for volume in worker["volumes"]] == [
        "/run/palimpsest/build-worker.key:ro",
        "/var/lib/palimpsest/build-worker",
    ]
    assert (tmp_path / "controller1/config/palimpsest.conf").exists()
    assert not (tmp_path / "worker1/config/palimpsest.conf").exists()


def test_all_three_hub_targets_share_canonical_workflow_policy():
    workflow = yaml.safe_load((ROOT / ".github/workflows/hub-docker.yml").read_text())
    steps = workflow["jobs"]["build-and-push"]["steps"]
    builds = [step["with"] for step in steps if step.get("uses") == "docker/build-push-action@v5"]
    targets = {"palimpsest-hub-api", "palimpsest-hub-worker", "palimpsest-hub-build-worker"}
    assert {build["target"] for build in builds} == targets
    for build in builds:
        assert build["context"] == "."
        assert build["file"] == "docker/hub/Dockerfile"
        assert build["push"] == "${{ github.event_name != 'pull_request' }}"
        assert "platforms" not in build, "Preserve the workflow's existing native platform policy"
    metadata = [step["with"] for step in steps if step.get("uses") == "docker/metadata-action@v5"]
    assert {entry["images"].rsplit("/", 1)[-1] for entry in metadata} == targets
    assert len({entry["tags"] for entry in metadata}) == 1
    assert workflow["jobs"]["build-and-push"]["needs"] == "test"


def test_worker_secret_is_root_owned_and_hidden_from_diffs():
    tasks = yaml.safe_load((ROLE / "tasks/config.yml").read_text())
    install = next(
        task
        for task in tasks
        if task.get("ansible.builtin.copy", {}).get("content") == "{{ palimpsest_build_worker_key }}"
    )
    args = install["ansible.builtin.copy"]
    assert args["owner"] == args["group"] == "root"
    assert args["mode"] == "0600"
    assert install["no_log"] is True and install["diff"] is False
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    assert defaults["enable_palimpsest_hub_build_worker"] in (False, "no")
    assert defaults["palimpsest_service_catalog"]["palimpsest-hub-build-worker"]["group"] == "palimpsest-build-worker"
    assert "palimpsest_services" not in defaults, "Do not reintroduce eagerly rendered secret-bearing service maps"


@pytest.mark.parametrize("capacity", [0, 256 * 1024**2 - 1, 64 * 1024**3 + 1])
def test_worker_rejects_unbounded_or_unsupported_image_scratch_before_docker(tmp_path, capacity):
    records, transcript = _run_lifecycle(
        tmp_path, ["deploy"], {"palimpsest_image_scratch_bytes": capacity}, expect_success=False
    )
    assert not _docker_records(records)
    assert "finite context/scratch bounds" in transcript


def test_worker_renders_explicit_small_bounded_scratch_override(tmp_path):
    records, _ = _run_lifecycle(tmp_path, ["deploy"], {"palimpsest_image_scratch_bytes": 256 * 1024**2})
    workers = [args for _, args in _docker_records(records) if args["name"] == "palimpsest_hub_build_worker"]
    assert workers
    assert all(int(args["env"]["PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES"]) == 256 * 1024**2 for args in workers)


def test_worker_reconfigure_keeps_identified_journal_on_its_original_volume(tmp_path):
    volume = tmp_path / "retained-volume"
    active = volume / "claim-cursor-retained"
    active.mkdir(parents=True)
    legacy = {"phase": "claim_pending", "protocol": "recipe"}
    identified = {"phase": "idle", "channel": "62843e8e-a279-468c-950a-ea28f1ebdfcf", "sequence": 30261}
    (volume / "worker.json").write_text(json.dumps(legacy))
    (active / "worker.json").write_text(json.dumps(identified))
    render_root = tmp_path / "render"
    render_root.mkdir()
    records, _ = _run_lifecycle(
        render_root,
        ["reconfigure"],
        {
            "palimpsest_build_worker_scratch_volume": "retained_claim_volume",
            "palimpsest_build_worker_scratch_path": "/var/lib/palimpsest/build-worker",
            "palimpsest_build_worker_work_path": "/var/lib/palimpsest/build-worker/claim-cursor-retained",
        },
    )
    worker = next(
        args
        for _, args in _docker_records(records)
        if args["name"] == "palimpsest_hub_build_worker" and args.get("state") == "started"
    )
    mount = next(item for item in worker["volumes"] if item.startswith("retained_claim_volume:"))
    container_root = Path(mount.split(":")[1])
    selected = volume / Path(worker["env"]["PALIMPSEST_HUB_BUILD_WORK_PATH"]).relative_to(container_root)
    assert json.loads((selected / "worker.json").read_text()) == identified
    assert json.loads((volume / "worker.json").read_text()) == legacy


@pytest.mark.parametrize(
    ("capacity", "storage", "memory", "scratch", "sizes"),
    [("small", "disk", "6g", 4294967296, ["0", "0"]), ("large", "ram", "62g", 53687091200, ["57", "56"])],
)
def test_worker_reconfigure_verifies_and_mounts_managed_profile(tmp_path, capacity, storage, memory, scratch, sizes):
    records, _ = _run_lifecycle(tmp_path, ["reconfigure"], _scaler_globals(capacity))
    containers = _docker_records(records)
    assert {args["name"] for _, args in containers} == {"palimpsest_hub_build_worker"}
    _, worker = next((host, args) for host, args in containers if args.get("state") == "started")
    assert worker["memory"] == worker["memory_swap"] == memory
    assert worker["env"]["PALIMPSEST_HUB_BUILD_WORKER_CAPACITY"] == capacity
    assert worker["env"]["PALIMPSEST_HUB_BUILD_WORKER_STORAGE"] == storage
    assert worker["env"]["PALIMPSEST_HUB_BUILD_WORK_PATH"] == "/var/lib/palimpsest/build-worker/worker"
    assert int(worker["env"]["PALIMPSEST_HUB_IMAGE_SCRATCH_BYTES"]) == scratch
    assert "/mnt/palimpsest-work:/var/lib/palimpsest/build-worker" in worker["volumes"]
    assert f"{tmp_path}/control:/run/palimpsest-build-control" in worker["volumes"]
    commands = _docker_records(records, "ansible.builtin.command")
    assert [args["argv"][-5:] for _, args in commands if "verify-storage" in args.get("argv", [])] == [
        ["verify-storage", capacity, str(scratch), *sizes]
    ]


@pytest.fixture(scope="module")
def previous_role(tmp_path_factory):
    """The role before the build scaler."""
    archive = subprocess.run(
        ["git", "archive", "--format=tar", "d603d59", str(ROLE.relative_to(ROOT))], cwd=ROOT, capture_output=True
    )
    if archive.returncode:
        pytest.skip("commit d603d59 is not in this checkout")
    target = tmp_path_factory.mktemp("previous")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")
    return target / ROLE.relative_to(ROOT)


@pytest.mark.parametrize("override", [{}, {"palimpsest_build_worker_work_path": "/var/lib/palimpsest/build-worker/a"}])
def test_default_containers_equal_the_ones_before_the_scaler(tmp_path, previous_role, override):
    rendered = []
    for name, role in (("same", previous_role), ("next", ROLE)):
        root = tmp_path / name
        root.mkdir()
        records, _ = _run_lifecycle(
            root,
            ["config", "start"],
            CONTROLLER_VARIABLES | override,
            hosts={"controller1": ["palimpsest", "control"], "worker1": ["palimpsest-build-worker"]},
            role=role,
        )
        containers = {args["name"]: args for _, args in _docker_records(records)}
        # Only the scratch directory of this test may differ.
        rendered.append(json.loads(json.dumps(containers, sort_keys=True).replace(str(root), "")))
    before, after = rendered
    assert set(after) == set(before) and len(after) == 4
    assert after == before


def test_capacity_scheduling_reaches_only_the_api(tmp_path):
    records, _ = _run_lifecycle(
        tmp_path,
        ["config", "start"],
        CONTROLLER_VARIABLES | {"palimpsest_hub_build_capacity_scheduling": True},
        hosts={"controller1": ["palimpsest", "control"], "worker1": ["palimpsest-build-worker"]},
    )
    env = {args["name"]: args.get("env", {}) for _, args in _docker_records(records)}
    names = ("PALIMPSEST_HUB_BUILD_CAPACITY_SCHEDULING", "PALIMPSEST_HUB_BUILD_LARGE_THRESHOLD_BYTES")
    assert [env["palimpsest_hub_api"][name] for name in names] == ["true", "1073741824"]
    assert not any(name in env["palimpsest_hub_build_worker"] for name in names)


@pytest.mark.parametrize("action", ["deploy", "reconfigure", "upgrade", "start", "stop", "destroy"])
def test_worker_maintenance_respects_a_pending_resize(tmp_path, action):
    control = tmp_path / "control"
    control.mkdir()
    (control / "hold").write_text(json.dumps({"transition": "abc123", "challenge": "x"}) + "\n")
    records, transcript = _run_lifecycle(tmp_path, [action], {}, expect_success=False)
    assert not _docker_records(records)
    assert "A resize holds this build worker" in transcript and "abc123" in transcript


@pytest.mark.parametrize("managed", [False, True])
def test_resize_that_starts_during_the_run_is_respected(tmp_path, managed):
    (tmp_path / "control").mkdir()
    records, transcript = _run_lifecycle(
        tmp_path,
        ["reconfigure"],
        _scaler_globals("small") if managed else {},
        expect_success=False,
        late_hold='{"transition": "abc123"}',
    )
    assert "A resize holds this build worker" in transcript
    names = {args["name"] for _, args in _docker_records(records)}
    assert names == (set() if managed else {"palimpsest_build_worker_scratch_init"}), "the worker was touched"


@pytest.mark.parametrize("mode", ["small", "large"])
def test_scaler_reconfigures_the_worker_it_holds(tmp_path, mode):
    (tmp_path / "control/journal").mkdir(parents=True)
    (tmp_path / "control/journal/worker.json").write_text("{}")
    (tmp_path / "control/hold").write_text(json.dumps({"transition": "abc123", "challenge": "x"}))
    environment = {"PALIMPSEST_BUILD_AUTOSCALE_TRANSITION": "abc123"}
    records, _ = _run_lifecycle(tmp_path, ["reconfigure"], _scaler_globals(mode), environment=environment)
    ((_, worker),) = _docker_records(records)
    assert (worker["name"], worker["state"]) == ("palimpsest_hub_build_worker", "started")


HELPER = """
import json, os, sys
from pathlib import Path
sys.path.insert(0, {operator!r})
import build_autoscale_guest as guest
order = Path(os.environ["GUEST_HELPER_ORDER"])
with order.open("a") as log:
    log.write(sys.argv[2] + "\\n")
control = order.parent / "control"
if sys.argv[2] == "role-lock" and os.environ.get("HOLD_BEFORE_LOCK"):
    (control / "hold").write_text(os.environ["HOLD_BEFORE_LOCK"])
if sys.argv[2] == "role-unlock":
    assert json.loads((control / "role.lock").read_text())["token"] == sys.argv[7]
def verify_storage(self, mode):
    if sys.argv[2] == "role-lock" and mode != (control / "mode").read_text():
        raise guest.Unsafe("guest scratch mode mismatch")
    return {{}}
guest.Guest.boot_id = lambda self: "test-boot"
guest.Guest.verify_storage = verify_storage
guest.Guest.verify_control = lambda self: {{}}
guest.main()
"""


def _run_with_helper(tmp_path, action, mode="small", *, order="", environment=None, expect_success=True):
    """The real role against the real lock of the worker VM helper; with boot identity and mount checks modelled."""
    control = tmp_path / "control"
    control.mkdir(exist_ok=True)
    if not (control / "mode").exists():
        (control / "mode").write_text(mode)
    (tmp_path / "helper.py").write_text(HELPER.format(operator=str(ROOT / "deploy/kolla/operator")))
    (tmp_path / "guest.json").write_text(json.dumps({"work_path": "/x", "control_path": str(control)}))
    (tmp_path / "order").write_text(order)
    _, transcript = _run_lifecycle(
        tmp_path,
        [action],
        _scaler_globals(mode)
        | {
            "palimpsest_build_worker_guest_helper": str(tmp_path / "helper.py"),
            "palimpsest_build_worker_guest_config": str(tmp_path / "guest.json"),
        },
        environment={"GUEST_HELPER_ORDER": str(tmp_path / "order"), **(environment or {})},
        expect_success=expect_success,
    )
    return (tmp_path / "order").read_text().split(), transcript, control / "role.lock"


@pytest.mark.parametrize("action", ["reconfigure", "stop", "destroy"])
def test_managed_container_is_only_touched_under_the_lock(tmp_path, action):
    order, _, lock = _run_with_helper(tmp_path, action)
    assert order[-3:] == ["role-lock", "container", "role-unlock"] and order.count("container") == 1
    assert not lock.exists()


def test_lock_is_returned_when_the_replacement_fails(tmp_path):
    order, transcript, lock = _run_with_helper(tmp_path, "reconfigure", order="fail\n", expect_success=False)
    assert "image pull failed" in transcript or "censored" in transcript
    assert order[-3:] == ["role-lock", "container", "role-unlock"] and not lock.exists()


@pytest.mark.parametrize(
    "action,problem",
    [("reconfigure", "drain"), ("reconfigure", "other-run"), ("reconfigure", "resized"), ("stop", "drain")],
)
def test_role_that_loses_the_lock_leaves_the_container_alone(tmp_path, action, problem):
    """All of it happens after the last separate look at the hold."""
    (tmp_path / "control").mkdir()
    environment, message = {}, "guest scratch mode mismatch"
    if problem == "drain":
        environment, message = {"HOLD_BEFORE_LOCK": '{"transition": "abc123"}'}, "A resize holds this build worker"
    elif problem == "other-run":
        (tmp_path / "control/role.lock").write_text(
            json.dumps(dict(token="fixture-other-role", boot_id="test-boot", created_at=1))
        )
        message = "another Kolla run"
    else:
        (tmp_path / "control/mode").write_text("large")
    order, transcript, lock = _run_with_helper(tmp_path, action, environment=environment, expect_success=False)
    assert message in transcript and "container" not in order and "role-unlock" not in order
    assert lock.exists() == (problem == "other-run")


def test_scaler_run_takes_the_lock_in_its_own_name(tmp_path):
    (tmp_path / "control").mkdir()
    (tmp_path / "control/hold").write_text('{"transition": "abc123"}')
    order, _, lock = _run_with_helper(
        tmp_path, "reconfigure", "large", environment={"PALIMPSEST_BUILD_AUTOSCALE_TRANSITION": "abc123"}
    )
    assert order[-3:] == ["role-lock", "container", "role-unlock"] and not lock.exists()


@pytest.mark.parametrize("override", ["environment", "variable", "wrong", "manual-hold"])
def test_worker_maintenance_override_names_the_transition(tmp_path, override):
    control = tmp_path / "control"
    control.mkdir()
    held = json.dumps({"transition": "abc123"})
    (control / "hold").write_text("maintenance\n" if override == "manual-hold" else held)
    records, _ = _run_lifecycle(
        tmp_path,
        ["stop"],
        {"palimpsest_build_worker_scaler_transition": "abc123"} if override == "variable" else {},
        environment={
            "PALIMPSEST_BUILD_AUTOSCALE_TRANSITION": {"environment": "abc123", "wrong": "abc"}.get(override, "")
        },
        expect_success=override != "wrong",
    )
    assert bool(_docker_records(records)) == (override != "wrong")


@pytest.mark.parametrize("action,allowed", [("reconfigure", False), ("stop", True), ("destroy", True)])
def test_unmanaged_worker_needs_the_journal_back_first(tmp_path, action, allowed):
    journal = tmp_path / "control/journal/worker.json"
    journal.parent.mkdir(parents=True)
    journal.write_text("{}")
    records, transcript = _run_lifecycle(tmp_path, [action], {"kolla_action": action}, expect_success=allowed)
    assert bool(_docker_records(records)) == allowed and ("export-journal" in transcript) != allowed


@pytest.mark.parametrize("capacity,storage", [("small", ""), ("large", "disk"), ("", "ram"), ("small", "nvme")])
def test_capacity_and_managed_storage_belong_together(tmp_path, capacity, storage):
    values = {"palimpsest_build_worker_capacity": capacity, "palimpsest_build_worker_managed_storage": storage}
    records, _ = _run_lifecycle(tmp_path, ["deploy"], values, expect_success=False)
    assert not _docker_records(records)
