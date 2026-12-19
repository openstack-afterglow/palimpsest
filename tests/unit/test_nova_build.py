from __future__ import annotations

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from palimpsest_local.errors import ArtifactValidationError
from palimpsest_local.nova_build import (
    NovaController,
    NovaCreateAborted,
    build_nova_layer_user_data,
    validate_build_spec,
)


@pytest.fixture
def spec():
    return {
        "schema": "palimpsest.nova-build.v1",
        "job_id": "one",
        "project_id": "project-one",
        "arch": "x86_64",
        "base_image_id": "base-one",
        "storage": {
            "volume_id": "12345678-1234-4567-8abc-123456789abc",
            "filesystem_uuid": "12345678-1234-4567-8abc-123456789abd",
            "size_gib": 100,
            "initialize": True,
        },
        "commands": [["/usr/bin/apt-get", "install", "-y", "package=1.0"]],
        "checks": [["/usr/bin/nvidia-smi"]],
    }


@pytest.mark.parametrize(
    "field,value",
    [("arch", "unknown"), ("mode", "nested-libvirt"), ("commands", []), ("checks", []), ("job_id", "../other")],
)
def test_unsafe_build_requests_fail_before_emission(spec, field, value):
    spec[field] = value
    with pytest.raises(ArtifactValidationError):
        build_nova_layer_user_data(spec)


def test_filesystem_and_parent_identity_are_not_inferred(spec):
    for value in ("/dev/vdb", "1234", "12345678-1234-4567-8ABC-123456789ABD"):
        changed = copy.deepcopy(spec)
        changed["storage"]["filesystem_uuid"] = value
        with pytest.raises(ArtifactValidationError):
            validate_build_spec(changed)
    spec["parent_layers"] = [{"digest": "sha256:" + "a" * 64, "size": 4096}] * 2
    with pytest.raises(ArtifactValidationError, match="unique"):
        validate_build_spec(spec)


class Provider:
    def __init__(self):
        self.servers = {}
        self.current_project_id = "project-one"
        self.flavor = {"id": "gpu", "extra_specs": {}}
        self.image = SimpleNamespace(get_image=lambda identity: {"id": identity, "status": "active"})
        self.network = SimpleNamespace(
            get_network=lambda identity: {"id": identity, "project_id": "project-one"},
            get_security_group=lambda identity: {"id": identity, "project_id": "project-one"},
        )
        self.compute = self
        self.block_storage = SimpleNamespace()

    def get_flavor(self, identity):
        return self.flavor

    def fetch_flavor_extra_specs(self, flavor):
        return {**flavor, "extra_specs": {"pci_passthrough:alias": "GPU:1,AUDIO:1"}}

    def create_server(self, **body):
        server = {
            "id": "server-one",
            "name": body["name"],
            "metadata": body["metadata"],
            "project_id": "project-one",
            "status": "ACTIVE",
            "addresses": {},
            "attached_volumes": [],
        }
        self.servers[server["id"]] = server
        return server

    def get_server(self, identity):
        return self.servers[identity]

    def delete_server(self, identity, *, ignore_missing):
        del self.servers[identity]

    def get(self, path, *, microversion):
        attachments = getattr(self, "volume_attachments", [])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"volumeAttachments": attachments})


def _request():
    return dict(
        job_id="job-one",
        name="worker-one",
        image_id="base",
        flavor_id="gpu",
        network_id="network",
        security_group_ids=["security"],
        user_data="#cloud-config\nusers: []\n",
    )


def _controller(tmp_path):
    root = tmp_path / "receipts"
    root.mkdir(mode=0o700)
    provider = Provider()
    return NovaController(provider, "project-one", root), provider


@pytest.mark.parametrize("volume_type", ["ceph_hdd", "a8075c40-bb0e-4d23-bb63-c1174397e0f5"])
def test_explicit_boot_type_is_bound_before_create_and_preserved_in_owned_receipt(tmp_path, volume_type):
    controller, provider = _controller(tmp_path)
    create = provider.create_server
    observed = []

    def check_original_intent(**body):
        intent = json.loads((controller.receipts / "job-one.json").read_text())
        assert intent["phase"] == "create-intent"
        assert intent["descriptor"]["boot_volume_type"] == volume_type
        assert body["block_device_mapping_v2"][0]["volume_type"] == volume_type
        assert body["block_device_mapping_v2"][0]["delete_on_termination"] is False
        encoded = json.dumps(intent["descriptor"], sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
        expected = "sha256:" + hashlib.sha256(encoded).hexdigest()
        assert intent["spec_digest"] == body["metadata"]["palimpsest_spec"] == expected
        without_type = {key: value for key, value in intent["descriptor"].items() if key != "boot_volume_type"}
        assert (
            expected
            != "sha256:"
            + hashlib.sha256(
                json.dumps(without_type, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
            ).hexdigest()
        )
        observed.append(expected)
        return create(**body)

    provider.create_server = check_original_intent
    created = controller.create(**_request(), boot_volume_type=volume_type)
    inspected = controller.inspect("job-one")
    assert observed == [created["spec_digest"]]
    assert inspected["descriptor"]["boot_volume_type"] == volume_type
    assert inspected["spec_digest"] == created["spec_digest"]


@pytest.mark.parametrize("volume_type", ["", " ceph_hdd", "../other", "ceph\0hdd", False, {}, "x" * 65])
def test_invalid_boot_type_is_refused_before_create_intent(tmp_path, volume_type):
    controller, provider = _controller(tmp_path)
    with pytest.raises(ArtifactValidationError, match="boot volume type"):
        controller.create(**_request(), boot_volume_type=volume_type)
    assert provider.servers == {}
    assert not list(controller.receipts.iterdir())


def test_older_nova_flavor_get_without_extra_specs_still_accepts_real_gpu_and_preserves_lifecycle(tmp_path):
    controller, provider = _controller(tmp_path)
    controller.create(**_request())
    active = controller.wait_active("job-one", timeout_seconds=1)
    assert active["phase"] == "active-not-ready"
    assert len(provider.servers) == 1
    with pytest.raises(ArtifactValidationError, match="intent already exists"):
        controller.create(**_request())
    assert len(provider.servers) == 1
    provider.servers["server-one"]["metadata"]["palimpsest_spec"] = "changed"
    with pytest.raises(ArtifactValidationError, match="identity"):
        controller.delete("job-one")
    assert "server-one" in provider.servers


def test_before_create_guard_receives_original_digest_after_durable_intent(tmp_path):
    controller, provider = _controller(tmp_path)
    checked = []

    def before_create(digest):
        receipt = json.loads((controller.receipts / "job-one.json").read_text())
        assert receipt["phase"] == "create-intent" and receipt["spec_digest"] == digest
        assert provider.servers == {}
        checked.append(digest)

    record = controller.create(**_request(), before_create=before_create)
    assert checked == [record["spec_digest"]] and record["phase"] == "created"
    assert len(provider.servers) == 1


def test_denied_before_create_guard_leaves_verified_abort_and_no_replay(tmp_path):
    controller, provider = _controller(tmp_path)

    def deny(digest):
        raise ArtifactValidationError("approval expired before allocation")

    with pytest.raises(NovaCreateAborted, match="approval expired"):
        controller.create(**_request(), before_create=deny)
    record = controller.inspect("job-one")
    assert record["phase"] == "aborted-before-request"
    assert record["request_started"] is False and record["uncertain_create"] is False
    assert provider.servers == {}
    with pytest.raises(ArtifactValidationError, match="intent already exists"):
        controller.create(**_request())


def test_lost_create_response_leaves_durable_uncertain_intent_not_a_second_vm(tmp_path):
    controller, provider = _controller(tmp_path)
    original = provider.create_server

    def response_lost(**body):
        original(**body)
        raise TimeoutError("response lost after accepted create")

    provider.create_server = response_lost
    with pytest.raises(TimeoutError):
        controller.create(**_request())
    assert controller.inspect("job-one")["uncertain_create"] is True
    with pytest.raises(ArtifactValidationError, match="intent already exists"):
        controller.create(**_request())
    assert len(provider.servers) == 1


def test_project_and_active_only_result_cannot_claim_build_success(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.current_project_id = "foreign"
    with pytest.raises(ArtifactValidationError, match="project"):
        controller.create(**_request())
    assert provider.servers == {}
    provider.current_project_id = "project-one"
    controller.create(**_request())
    with pytest.raises(ArtifactValidationError, match="successful"):
        controller.record_guest_result("job-one", {"status": "ACTIVE"})
    assert json.loads((controller.receipts / "job-one.json").read_text())["phase"] == "created"


def test_delete_refuses_changed_boot_volume_retention(tmp_path):
    controller, provider = _controller(tmp_path)
    controller.create(**_request())
    provider.volume_attachments = [{"volumeId": "boot", "delete_on_termination": True}]
    with pytest.raises(ArtifactValidationError, match="retention"):
        controller.delete("job-one")
    assert "server-one" in provider.servers
    provider.volume_attachments[0]["delete_on_termination"] = False
    controller.delete("job-one")
    assert "server-one" not in provider.servers


@pytest.mark.parametrize("contents", [None, "{invalid JSON"])
def test_public_nova_build_reports_config_failure_without_traceback(tmp_path, capsys, contents):
    from palimpsest_local.cli import main

    path = tmp_path / "nova-build.json"
    if contents is not None:
        path.write_text(contents)
    assert main(["build", "--executor", "nova", "--nova-config", str(path), "-t", "layer"]) == 1
    captured = capsys.readouterr()
    assert "config" in captured.err.lower() or "json" in captured.err.lower()
    assert "Traceback" not in captured.err


def test_creation_receipt_preserves_original_flavor_after_provider_definition_changes(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.flavor.update(name="gpu-original", vcpus=8, ram=16384, disk=0)
    controller.create(**_request())
    provider.flavor.update(name="gpu-renamed", ram=32768)
    provider.servers["server-one"]["flavor"] = {"original_name": "gpu-original", "vcpus": 8, "ram": 16384}
    evidence = controller.wait_active("job-one", timeout_seconds=1)
    assert evidence["flavor_at_request"]["name"] == "gpu-original"
    assert evidence["flavor_at_request"]["ram"] == 16384
    assert evidence["flavor_at_allocation"]["ram"] == 16384
    provider.servers["server-one"]["flavor"] = None
    assert controller.inspect("job-one")["flavor_at_allocation"] is None


@pytest.fixture
def nova_cli_build(tmp_path, monkeypatch, spec):
    from palimpsest_local import cloud_cli

    identity, known_hosts = tmp_path / "identity", tmp_path / "known-hosts"
    identity.write_text("fixture")
    known_hosts.write_text("fixture")
    config = {
        "spec": spec,
        "project_id": spec["project_id"],
        "assets_root": "/srv/palimpsest/assets",
        "ssh": {
            "user": "builder",
            "identity_file": str(identity),
            "known_hosts": str(known_hosts),
            "python": "/opt/worker/bin/python",
        },
        "launch": {"job_id": spec["job_id"], "image_id": spec["base_image_id"]},
    }
    events = []
    controller = SimpleNamespace(
        create=lambda **kwargs: events.append(("create", kwargs)),
        wait_active=lambda job: {
            "addresses": {"net": [{"addr": "10.0.0.1", "OS-EXT-IPS:type": "fixed", "version": 4}]}
        },
        record_guest_result=lambda job, result: events.append(("guest-result", job, result)),
        inspect=lambda job: {"job_id": job, "phase": "guest-verified"},
    )
    monkeypatch.setattr(cloud_cli, "_controller", lambda actual: controller)
    result = {
        "schema": "palimpsest.nova-build-result.v1",
        "status": "success",
        "job_id": spec["job_id"],
        "project_id": spec["project_id"],
        "boot_id": "fixture-boot",
        "checks_succeeded": 1,
        "recipe_digest": cloud_cli.spec_digest(validate_build_spec(spec)),
    }
    return cloud_cli, config, result, events


def test_nova_build_terminal_unit_failure_stops_promptly_and_retains_resources(nova_cli_build, monkeypatch):
    module, config, result, events = nova_cli_build
    from palimpsest_local.errors import PalimpsestError

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert "sudo -n cat /srv/palimpsest/builds/one/result.json" in argv[-1]
        assert "systemctl is-failed --quiet palimpsest-nova-build.service" in argv[-1]
        assert "HostKeyAlias=one" in argv
        return SimpleNamespace(returncode=42, stdout="")

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(
        module, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: pytest.fail("terminal failure slept"))
    )
    with pytest.raises(PalimpsestError, match="service failed.*resources and journal retained"):
        module.run_nova_build(config, name="asset")
    assert len(calls) == 1
    assert [event[0] for event in events] == ["create"]


def test_nova_build_probe_timeout_continues_with_original_deadline(nova_cli_build, monkeypatch):
    module, config, result, events = nova_cli_build
    calls, sleeps = [], []
    clock = iter([100, 100, 14495, 14499])

    def run(argv, **kwargs):
        calls.append((argv, kwargs["timeout"]))
        if len(calls) == 1:
            raise module.subprocess.TimeoutExpired(argv, kwargs["timeout"])
        if len(calls) == 2:
            return SimpleNamespace(returncode=0, stdout=json.dumps(result))
        assert "register-build" in argv[-1]
        return SimpleNamespace(returncode=0, stdout='{"asset_id":"verified"}')

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=sleeps.append))
    published = module.run_nova_build(config, name="asset")
    assert published["asset"] == {"asset_id": "verified"}
    assert [timeout for argv, timeout in calls] == [30, 1, 3600]
    assert calls[0][0] == calls[1][0]
    assert sleeps == [5]
    assert [event[0] for event in events] == ["create", "guest-result"]


def test_nova_build_uncertain_registration_timeout_is_typed_and_never_replayed(nova_cli_build, monkeypatch):
    module, config, result, events = nova_cli_build
    from palimpsest_local.errors import PalimpsestError

    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout=json.dumps(result))
        assert "register-build" in argv[-1]
        assert kwargs["timeout"] == 3600
        raise module.subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(module.subprocess, "run", run)
    monkeypatch.setattr(
        module, "time", SimpleNamespace(monotonic=lambda: 100, sleep=lambda _: pytest.fail("unexpected retry"))
    )
    with pytest.raises(PalimpsestError, match="registration timed out.*uncertain.*volumes retained") as failed:
        module.run_nova_build(config, name="asset")
    assert isinstance(failed.value.__cause__, module.subprocess.TimeoutExpired)
    assert len(calls) == 2
    assert [event[0] for event in events] == ["create", "guest-result"]


class CloneStorage:
    def __init__(self, provider, *, clone_status="available", source_id="11111111-1111-4111-8111-111111111111"):
        self.provider, self.clone_status, self.created = provider, clone_status, []
        self.volumes = {
            source_id: {
                "id": source_id,
                "project_id": "project-one",
                "status": "available",
                "size": 16,
                "volume_type": "ceph_hdd",
                "metadata": {"readonly": "True"},
                "attachments": [],
            },
        }
        self.raise_on_create = None
        self.mismatch = {}

    def get_volume(self, identity):
        return self.volumes[identity]

    def create_volume(self, **body):
        intent = json.loads((self.provider.receipts / "job-one.json").read_text())
        assert intent["phase"] == "consumer-clone-intent" and intent["consumer_clones"][-1]["clone_volume_id"] is None
        assert self.provider.servers == {}
        if self.raise_on_create:
            raise self.raise_on_create
        identity = f"22222222-2222-4222-8222-{len(self.created):012d}"
        self.created.append(body)
        self.volumes[identity] = {
            "id": identity,
            "project_id": "project-one",
            "status": self.clone_status,
            "source_volume_id": body["source_volid"],
            "attachments": [],
            **self.mismatch,
        }
        return {"id": identity}


def test_read_only_binding_attaches_a_private_cow_clone_never_the_shared_source(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    source = "11111111-1111-4111-8111-111111111111"
    provider.block_storage = storage = CloneStorage(provider)
    bodies = []
    create = provider.create_server
    provider.create_server = lambda **body: bodies.append(body) or create(**body)
    record = controller.create(**_request(), data_volumes=[{"id": source, "read_only": True}])
    (clone_body,) = storage.created
    assert clone_body["source_volid"] == source and clone_body["size"] == 16 and clone_body["volume_type"] == "ceph_hdd"
    attached = [m["uuid"] for m in bodies[0]["block_device_mapping_v2"][1:]]
    assert attached == ["22222222-2222-4222-8222-000000000000"] and source not in attached
    assert all(m["delete_on_termination"] is False for m in bodies[0]["block_device_mapping_v2"])
    assert record["consumer_clones"] == [{"source_volume_id": source, "clone_volume_id": attached[0]}]
    assert record["phase"] == "created" and record["descriptor"]["volumes"] == [{"id": source, "read_only": True}]


def test_failed_clone_requests_no_server_and_keeps_the_clone_in_the_receipt(tmp_path, monkeypatch):
    import palimpsest_local.nova_build as nova_build

    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = CloneStorage(provider, clone_status="error")
    monkeypatch.setattr(nova_build.time, "sleep", lambda seconds: None)
    with pytest.raises(ArtifactValidationError, match="consumer clone"):
        controller.create(
            **_request(), data_volumes=[{"id": "11111111-1111-4111-8111-111111111111", "read_only": True}]
        )
    record = json.loads((controller.receipts / "job-one.json").read_text())
    assert provider.servers == {} and record["phase"] == "consumer-clone-failed"
    inspected = controller.inspect("job-one")
    assert inspected["uncertain_create"] is False and inspected["uncertain_clone"] is False
    assert record["consumer_clones"][0]["clone_volume_id"] == "22222222-2222-4222-8222-000000000000"
    with pytest.raises(ArtifactValidationError, match="intent already exists"):
        controller.create(
            **_request(), data_volumes=[{"id": "11111111-1111-4111-8111-111111111111", "read_only": True}]
        )


def test_unmarked_shared_source_is_refused_before_any_intent_or_clone(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = storage = CloneStorage(provider)
    storage.volumes["11111111-1111-4111-8111-111111111111"]["metadata"] = {}
    with pytest.raises(ArtifactValidationError, match="read-only"):
        controller.create(
            **_request(), data_volumes=[{"id": "11111111-1111-4111-8111-111111111111", "read_only": True}]
        )
    assert storage.created == [] and not list(controller.receipts.iterdir())


def _source(storage, identity):
    storage.volumes[identity] = {**storage.volumes["11111111-1111-4111-8111-111111111111"], "id": identity}


def test_two_read_only_sources_attach_their_clones_in_binding_order(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = storage = CloneStorage(provider)
    second = "33333333-3333-4333-8333-333333333333"
    _source(storage, second)
    bodies = []
    create = provider.create_server
    provider.create_server = lambda **body: bodies.append(body) or create(**body)
    record = controller.create(
        **_request(),
        data_volumes=[
            {"id": "11111111-1111-4111-8111-111111111111", "read_only": True},
            {"id": second, "read_only": True},
        ],
    )
    assert [b["source_volid"] for b in storage.created] == ["11111111-1111-4111-8111-111111111111", second]
    attached = [m["uuid"] for m in bodies[0]["block_device_mapping_v2"][1:]]
    assert attached == [c["clone_volume_id"] for c in record["consumer_clones"]] and len(set(attached)) == 2


def test_clones_take_their_binding_slot_between_writable_volumes(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = storage = CloneStorage(provider)
    first, last = "55555555-5555-4555-8555-555555555555", "66666666-6666-4666-8666-666666666666"
    for identity in (first, last):
        storage.volumes[identity] = {
            "id": identity,
            "project_id": "project-one",
            "status": "available",
            "attachments": [],
        }
    bodies = []
    create = provider.create_server
    provider.create_server = lambda **body: bodies.append(body) or create(**body)
    controller.create(
        **_request(),
        data_volumes=[
            {"id": first, "read_only": False},
            {"id": "11111111-1111-4111-8111-111111111111", "read_only": True},
            {"id": last, "read_only": False},
        ],
    )
    attached = [m["uuid"] for m in bodies[0]["block_device_mapping_v2"][1:]]
    assert attached == [first, "22222222-2222-4222-8222-000000000000", last]


def test_uncertain_clone_request_keeps_intent_requests_no_server_and_refuses_rerun(tmp_path):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = storage = CloneStorage(provider)
    storage.raise_on_create = TimeoutError("response lost")
    binding = [{"id": "11111111-1111-4111-8111-111111111111", "read_only": True}]
    with pytest.raises(TimeoutError):
        controller.create(**_request(), data_volumes=binding)
    record = json.loads((controller.receipts / "job-one.json").read_text())
    assert record["phase"] == "consumer-clone-intent" and record["consumer_clones"][0]["clone_volume_id"] is None
    assert provider.servers == {}
    inspected = controller.inspect("job-one")
    assert inspected["uncertain_create"] is False and inspected["uncertain_clone"] is True
    with pytest.raises(ArtifactValidationError, match="intent already exists"):
        controller.create(**_request(), data_volumes=binding)


@pytest.mark.parametrize(
    "mismatch",
    [
        {"project_id": "other"},
        {"source_volume_id": "44444444-4444-4444-8444-444444444444"},
        {"attachments": [{"server_id": "x"}]},
    ],
)
def test_mismatched_clone_identity_fails_without_server(tmp_path, mismatch):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = storage = CloneStorage(provider)
    storage.mismatch = mismatch
    with pytest.raises(ArtifactValidationError, match="does not match"):
        controller.create(
            **_request(), data_volumes=[{"id": "11111111-1111-4111-8111-111111111111", "read_only": True}]
        )
    assert provider.servers == {}
    assert json.loads((controller.receipts / "job-one.json").read_text())["phase"] == "consumer-clone-failed"


@pytest.mark.parametrize("state", [{"status": "in-use"}, {"attachments": [{"server_id": "x"}]}])
def test_attached_or_busy_source_is_refused_before_any_intent(tmp_path, state):
    controller, provider = _controller(tmp_path)
    provider.receipts = controller.receipts
    provider.block_storage = storage = CloneStorage(provider)
    storage.volumes["11111111-1111-4111-8111-111111111111"].update(state)
    with pytest.raises(ArtifactValidationError, match="available and unattached"):
        controller.create(
            **_request(), data_volumes=[{"id": "11111111-1111-4111-8111-111111111111", "read_only": True}]
        )
    assert storage.created == [] and not list(controller.receipts.iterdir())
