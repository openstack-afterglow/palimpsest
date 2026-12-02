"""M5.2 parser, closed field policy, and pure managed projection."""

import json

import pytest

from palimpsest_hub.services import devcontainer as dc
from palimpsest_hub.services.instances import validate_runtime

PATH = ".devcontainer/devcontainer.json"


def convert(**overrides):
    return dc.convert(json.dumps({"build": {"dockerfile": "Dockerfile"}, **overrides}).encode(), PATH)


def refused(code, pointer, **overrides):
    with pytest.raises(dc.DevcontainerError) as err:
        convert(**overrides)
    detail = err.value.detail
    assert any(d["code"] == code and d["pointer"] == pointer for d in detail["diagnostics"]), detail
    return detail


@pytest.mark.parametrize(
    "key",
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
        "mounts",
        "workspaceMount",
        "privileged",
        "capAdd",
        "securityOpt",
        "runArgs",
        "appPort",
        "portsAttributes",
        "otherPortsAttributes",
        "secrets",
    ),
)
@pytest.mark.parametrize("value", (None, {}, [], False, "never-run-this"))
def test_presence_denials(key, value):
    receipt = refused("devcontainer_policy_denied", "/" + key, **{key: value})
    assert "never-run-this" not in str(receipt)


@pytest.mark.parametrize(
    "key",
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
        "customizations",
    ),
)
def test_unsupported_fields(key):
    refused("devcontainer_unsupported", "/" + key, **{key: {"fixture": "value"}})


@pytest.mark.parametrize("key", ("options", "cacheFrom"))
def test_unsupported_build_fields(key):
    refused("devcontainer_unsupported", "/build/" + key, build={"dockerfile": "Dockerfile", key: []})


def test_jsonc_comments_path_selection_and_precedence():
    raw = rb"""// comment
    {"build":{"dockerfile":"Dockerfile","context":"..", "args":{"NOTE":"//a /*b*/ $5"}, "target":"dev"},
    "$schema":"https://example.invalid/devcontainer.json", /* ignored */ "customizations":{},
    "workspaceFolder":"/src", "containerUser":"1000", "remoteUser":"tool",
    "containerEnv":{"A":"container", "C":"remove"}, "remoteEnv":{"A":"session", "C":null}, "forwardPorts":[]}
    """
    plan = dc.convert(raw, PATH)
    assert plan.build == dc.BuildInputs(".devcontainer/Dockerfile", ".", (("NOTE", "//a /*b*/ $5"),), "dev")
    assert [notice.pointer for notice in plan.notices] == ["/$schema", "/customizations"]
    assert plan.digest == dc.convert(raw, PATH).digest
    assert plan.digest == dc.convert(raw.replace(b"// comment", b"// different comment"), PATH).digest
    assert plan.digest != dc.convert(raw.replace(b'"/src"', b'"/other"'), PATH).digest
    effective = dc.project(plan.dev.to_dict(), runtime(env=["PATH=/image/bin", "HOME=/wrong", "A=base", "OTHER=ok"]))
    assert (effective.workspace, effective.workload_user, effective.session_user) == ("/src", "1000", "tool")
    assert effective.workload_env == {
        "PATH": "/image/bin",
        "HOME": "/",
        "A": "container",
        "C": "remove",
        "OTHER": "ok",
    }
    assert effective.session_env == {"PATH": "/image/bin", "HOME": "/", "A": "session", "OTHER": "ok"}
    assert effective.excluded_oci_env


def test_legacy_and_token_paths_have_identical_normalization():
    one = dc.convert(rb'{"dockerFile":"../Dockerfile","context":"..","build":{"args":{"X":"$5"}}}', PATH)
    two = convert(
        build={
            "dockerfile": "${localWorkspaceFolder}/Dockerfile",
            "context": "${localWorkspaceFolder}",
            "args": {"X": "$5"},
        }
    )
    assert one.build == two.build and one.digest == two.digest
    assert convert().build.context == ".devcontainer"
    refused("devcontainer_conflict", "/build", dockerFile="Dockerfile")
    refused("devcontainer_invalid", "/context", context="..")


@pytest.mark.parametrize(
    "path",
    (
        "../../outside",
        "/etc/os-release",
        "C:outside",
        "//host/share",
        "a\\b",
        "a//b",
        "a/../b",
        "a/.git/x",
        "${localWorkspaceFolder}/../b",
        "${localWorkspaceFolder}/",
    ),
)
def test_invalid_build_paths(path):
    refused("devcontainer_invalid", "/build/dockerfile", build={"dockerfile": path})


@pytest.mark.parametrize(
    "token", ("${localEnv:PATH}", "${", "abc${localWorkspaceFolder}", "${localWorkspaceFolder}/${localWorkspaceFolder}")
)
def test_substitutions_are_refused_after_decoding_without_reflection(token):
    escaped = json.dumps(token).replace("$", "\\u0024")
    raw = ('{"build":{"dockerfile":"Dockerfile"},\n"remoteEnv":{"untrustedName":' + escaped + "}}").encode()
    with pytest.raises(dc.DevcontainerError) as err:
        dc.convert(raw, PATH)
    (event,) = err.value.detail["diagnostics"]
    assert event["pointer"] == "/remoteEnv" and event["code"] == "devcontainer_unsupported"
    assert event["line"] == 2 and event["column"] > 1
    assert token not in str(err.value.detail) and "untrustedName" not in str(err.value.detail)
    refused("devcontainer_unsupported", "/build/dockerfile", build={"dockerfile": token})
    refused("devcontainer_unsupported", "/$schema", **{"$schema": f"https://example.invalid/{token}"})


def test_untrusted_keys_do_not_enter_diagnostics_and_diagnostic_order_is_bounded():
    result = refused("devcontainer_unsupported", "/remoteEnv", remoteEnv={"${unknown}": "anything"})
    assert "${unknown}" not in str(result)
    args = {f"bad-key-{index}": "hidden" for index in range(40)}
    summary = refused("devcontainer_invalid", "/build/args", build={"dockerfile": "Dockerfile", "args": args})
    assert len(summary["diagnostics"]) == 32 and summary["truncated"]
    assert "bad-key-" not in str(summary) and "hidden" not in str(summary)
    summary = refused("devcontainer_unsupported", "", **{"bad-key-name": "secret"})
    assert "bad-key-name" not in str(summary) and "secret" not in str(summary)


@pytest.mark.parametrize(
    "ports", ("8080", ["8080"], ["other:8080"], [1023], [65536], [True], [1024, 1024], list(range(1024, 1041)))
)
def test_malformed_forward_ports_fail_before_policy(ports):
    refused("devcontainer_invalid", "/forwardPorts", forwardPorts=ports)


def test_valid_forward_ports_are_denied_except_empty():
    assert convert(forwardPorts=[]).digest == convert().digest
    refused("devcontainer_policy_denied", "/forwardPorts", forwardPorts=[1024, 65535])


@pytest.mark.parametrize(
    "key",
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
        "PALIMPSEST_X",
        "LD_PRELOAD",
        "DYLD_PATH",
        "SSH_AUTH_SOCK",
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
        "MALLOC_CHECK_",
        "GIT_CONFIG",
        "BASH_FUNC_example",
    ),
)
def test_config_env_reservations_and_oci_filtering(key):
    refused("devcontainer_policy_denied", "/containerEnv", containerEnv={key: "secret"})
    refused("devcontainer_policy_denied", "/remoteEnv", remoteEnv={key: None})
    projected = dc.project({}, runtime(env=[key + "=image"]))
    assert projected.excluded_oci_env is (key != "PATH")
    assert (projected.workload_env.get(key) == "image") is (key == "PATH")
    for profile in ({"workload_env": {key: "old"}}, {"session_env": {key: None}}):
        with pytest.raises(dc.DevcontainerError, match="Reserved map key"):
            dc.project(profile, runtime())


@pytest.mark.parametrize("value", ("root", "0", "00", "user:group", "", False))
def test_config_root_or_group_override_is_denied(value):
    refused("devcontainer_policy_denied", "/containerUser", containerUser=value)
    refused("devcontainer_policy_denied", "/remoteUser", remoteUser=value)


@pytest.mark.parametrize("cwd", ("/", "relative", "/a/../b", "/a/./b", "/etc/work", "/proc", "/work/", "/work//x"))
def test_workspace_must_be_canonical_and_outside_control_trees(cwd):
    refused("devcontainer_invalid", "/workspaceFolder", workspaceFolder=cwd)


@pytest.mark.parametrize(
    "content",
    (
        b'{"x":1,"\\u0078":2}',
        b'{"x":{"y":1,"y":2}}',
        b'{"build":{},}',
        b'{"build":[1,]}',
        b"[]",
        b"{}{}",
        b"{}/*",
        b"\xef\xbb\xbf{}",
        b'{"x":"\xff"}',
        b'{"x":"\\ud800"}',
        b'{"\\u0000":"x"}',
        b'{"build":NaN}',
        b'{"build":Infinity}',
    ),
)
def test_invalid_jsonc_precedes_semantic_classification(content):
    with pytest.raises(dc.DevcontainerError) as err:
        dc.convert(content, PATH)
    assert err.value.detail["code"] == "devcontainer_invalid"


@pytest.mark.parametrize(
    ("content", "status"),
    (
        (b" " * (65536 + 1), 413),
        (b'{"x":' + b"[" * 16 + b"0" + b"]" * 16 + b"}", 422),
        (json.dumps({"x": [[None] * 128 for _ in range(8)]}).encode(), 422),
        (json.dumps({"x": [None] * 129}).encode(), 422),
        (json.dumps({str(i): None for i in range(129)}).encode(), 422),
        (json.dumps({"é" * 65: None}).encode(), 422),
        (json.dumps({"n": "é" * 2049}).encode(), 422),
    ),
)
def test_parser_limits(content, status):
    with pytest.raises(dc.DevcontainerError) as err:
        dc.convert(content, PATH)
    assert (err.value.detail["code"], err.value.status) == ("devcontainer_limit", status)


def runtime(**values):
    return {"entrypoint": ["/bin/true"], "cmd": [], "env": [], "working_dir": "/", "user": "1000", **values}


def test_managed_only_env_limits_and_workspace_default():
    assert dc.project({}, runtime()).workspace == "/workspace"
    assert dc.project({}, runtime(working_dir="")).workspace == "/workspace"
    assert dc.project({}, runtime(working_dir="/valid")).workspace == "/valid"
    assert dc.project({"workload_user": "1001"}, runtime(user="0")).session_user == "1001"
    assert dc.project({}, runtime(env=["A" * 128 + "=1"])).workload_env["A" * 128] == "1"
    for value in (
        runtime(env=["A" * 129 + "=1"]),
        runtime(env=["X=one", "X=two"]),
        runtime(user="0"),
        runtime(working_dir="/etc"),
        runtime(env=[f"KEY{i}=" + "a" * 3000 for i in range(3)]),
    ):
        assert validate_runtime(value) == value
        with pytest.raises(dc.DevcontainerError) as err:
            dc.project({}, value)
        assert err.value.detail["code"] == "devcontainer_policy_denied"
    refused(
        "devcontainer_policy_denied",
        "/build/args",
        build={"dockerfile": "Dockerfile", "args": {"BUILDKIT_SECRET": "no"}},
    )
    refused("devcontainer_invalid", "/containerEnv", containerEnv={"A": None})
    refused("devcontainer_limit", "/remoteEnv", remoteEnv={f"KEY{i}": None for i in range(65)})


def test_admission_caps_combined_effective_env_bytes_after_overrides():
    env = {"A": "é" * 2048, "B": "é" * 2048}
    refused("devcontainer_policy_denied", "", containerEnv=env)
    plan = convert(containerEnv=env, remoteEnv={"B": None})
    projected = dc.project(plan.dev.to_dict(), runtime())
    assert projected.workload_env["B"] == env["B"]
    assert "B" not in projected.session_env
    with pytest.raises(dc.DevcontainerError, match="Effective environment exceeds 16 KiB"):
        dc.project(plan.dev.to_dict(), runtime(env=["EXTRA=" + "a" * 2048]))


def volume_plan(mounts, **overrides):
    raw = json.dumps({"build": {"dockerfile": "Dockerfile"}, "mounts": mounts, **overrides}).encode()
    return dc.convert(raw, PATH, dc.VOLUME_POLICY_VERSION)


def test_volume_forms_seal_canonical_intents_without_projecting_them():
    object_form = {"source": "a.b_c-0", "target": "/workspaces/cache", "type": "volume", "readonly": True}
    one = volume_plan([object_form, "type=volume,source=other,target=/mnt/results"])
    two = volume_plan(
        [
            "readonly,target=/workspaces/cache,source=a.b_c-0,type=volume",
            {"type": "volume", "source": "other", "target": "/mnt/results", "readonly": False},
        ]
    )
    assert one.version == 2 and one.digest == two.digest
    assert one.build == convert().build
    assert dc.project(one.dev.to_dict(), runtime()) == dc.project({}, runtime())
    assert one.dev.to_dict() == {
        "mounts": [
            {"source": "a.b_c-0", "target": "/workspaces/cache", "readonly": True},
            {"source": "other", "target": "/mnt/results", "readonly": False},
        ]
    }
    assert "/workspaces/cache" not in repr(one)
    assert volume_plan([]).dev.to_dict() == {"mounts": []}
    assert convert().dev.to_dict() == {}
    refused("devcontainer_policy_denied", "/mounts", mounts=[])


@pytest.mark.parametrize(
    ("element", "code"),
    [
        ({}, "invalid"),
        (None, "invalid"),
        ({"type": "volume", "target": "/mnt/cache"}, "invalid"),
        ({"type": "volume", "source": "cache", "target": "/mnt/cache", "readonly": 1}, "invalid"),
        ("type=volume,source=cache,target=/mnt/cache,readonly=true", "invalid"),
        ("type=volume,source=cache,source=other,target=/mnt/cache", "invalid"),
        ("type=volume, source=cache,target=/mnt/cache", "invalid"),
        ("type=volume,source=cache,target='/mnt/cache'", "invalid"),
        ("type=volume,source=cache,target=/mnt/cache,", "invalid"),
        ("type=volume,source=cache,target=/mnt/cache=something", "invalid"),
        ("type=volume,source=cache,target=/mnt/cache,untrusted-option=secret", "unsupported"),
        ("type=volume,source=cache,target=/mnt/${secret}", "unsupported"),
        ({"type": "volume", "source": "${secret}", "target": "/mnt/cache"}, "unsupported"),
        ("type=bind,source=/etc/secret,target=/mnt/cache", "policy_denied"),
        ("type=device,source=/dev/null,target=/mnt/cache", "policy_denied"),
        ("type=tmpfs,target=/mnt/cache", "policy_denied"),
        ("type=socket,source=/run/docker.sock,target=/mnt/cache", "policy_denied"),
        ({"type": "bind", "source": 123, "target": "/mnt/cache"}, "invalid"),
    ],
)
def test_volume_shape_type_and_token_refusals(element, code):
    with pytest.raises(dc.DevcontainerError) as caught:
        volume_plan([element])
    assert caught.value.detail["code"] == "devcontainer_" + code
    assert caught.value.detail["diagnostics"][0]["pointer"].startswith("/mounts/0")
    assert "secret" not in str(caught.value.detail) and "untrusted-option" not in str(caught.value.detail)


@pytest.mark.parametrize(
    ("target", "code"),
    [
        ("/", "invalid"),
        ("/mnt", "policy_denied"),
        ("/home", "policy_denied"),
        ("/home/alice", "policy_denied"),
        ("/mntx/a", "policy_denied"),
        ("/tmp/a", "policy_denied"),
        ("/.palimpsest/private", "policy_denied"),
        ("/lib64/a", "policy_denied"),
        ("/run/a", "policy_denied"),
        ("/var/lib/palimpsest/a", "policy_denied"),
        ("/etc/a", "policy_denied"),
        ("/root/a", "policy_denied"),
        ("/opt/a", None),
        ("/home/alice/a", None),
        ("/srv/a", None),
        ("/mnt/a", None),
        ("/data/a", None),
        ("/workspaces/a", None),
        ("/dev/a", "invalid"),
        ("/proc/a", "invalid"),
        ("/sys/a", "invalid"),
        ("//mnt/a", "invalid"),
        ("/mnt/a/", "invalid"),
        ("/mnt/./a", "invalid"),
        ("/mnt/../a", "invalid"),
        ("/mnt//a", "invalid"),
        ("/mnt/a:b", "invalid"),
        ("/mnt/a\\b", "invalid"),
        ("/mnt/a\x00b", "invalid"),
        ("/mnt/" + "é" * 510, "invalid"),
    ],
)
def test_volume_target_boundaries(target, code):
    mount = {"source": "cache", "target": target, "type": "volume"}
    if code is None:
        assert volume_plan([mount]).dev.mounts == (dc.MountIntent("cache", target, False),)
    else:
        with pytest.raises(dc.DevcontainerError) as caught:
            volume_plan([mount])
        assert caught.value.detail["code"] == "devcontainer_" + code


def test_volume_slots_conflicts_and_workspace_cover():
    mounts = [f"type=volume,source=x{i},target=/mnt/x{i}" for i in range(9)]
    assert len(volume_plan(mounts[:8]).dev.mounts) == 8
    for selected, code, message in (
        (mounts, "policy_denied", "At most eight volumes"),
        ([mounts[0], mounts[0]], "invalid", "cannot repeat a volume name"),
        ([mounts[0], "type=volume,source=x1,target=/mnt/x0"], "policy_denied", "cannot repeat a guest target"),
        ([mounts[0], "type=volume,source=x1,target=/mnt/x0/data"], "policy_denied", "cannot overlap"),
        ([mounts[0]], "policy_denied", "covers the workspace"),
    ):
        cwd = "/mnt/x0/project" if selected == [mounts[0]] else "/workspace"
        with pytest.raises(dc.DevcontainerError) as caught:
            volume_plan(selected, workspaceFolder=cwd)
        assert caught.value.detail["code"] == "devcontainer_" + code
        assert message in str(caught.value)


@pytest.mark.parametrize("name", ["foo", "a" * 63, "a.-_00", "A", "-a", "a" * 64, "a/b", " "])
def test_volume_logical_name_matches_local_cli(name):
    import argparse

    from palimpsest_local.cli import _parse_run_volume

    try:
        local = _parse_run_volume(f"{name}:/mnt/cache:ro")
    except argparse.ArgumentTypeError:
        with pytest.raises(dc.DevcontainerError, match="invalid name"):
            volume_plan([{"type": "volume", "source": name, "target": "/mnt/cache", "readonly": True}])
    else:
        assert volume_plan([f"type=volume,source={name},target=/mnt/cache,readonly"]).dev.mounts == (
            dc.MountIntent(local.name, local.target, local.read_only),
        )
