"""Canonical OCI process configuration for the future guest PID1."""

from __future__ import annotations

import pytest

from palimpsest_local.errors import ArtifactValidationError
from palimpsest_local.oci_process import (
    OCI_DEFAULT_PATH,
    OCIProcessSpec,
    OCIUserSpec,
    oci_path_candidates,
    resolve_oci_user,
)


def test_process_config_preserves_literal_argv_environment_and_identity() -> None:
    process = OCIProcessSpec.from_config(
        {
            "Entrypoint": ["/usr/bin/demo", "$(not-a-shell)"],
            "Cmd": ["line\nwith-newline", ""],
            "Env": ["PATH=/usr/bin:/bin", "MESSAGE=$HOME; still literal"],
            "WorkingDir": "/srv/../work",
            "User": "1000:staff",
            "StopSignal": "TERM",
        }
    )

    assert process.argv == ("/usr/bin/demo", "$(not-a-shell)", "line\nwith-newline", "")
    assert process.environment == (("PATH", "/usr/bin:/bin"), ("MESSAGE", "$HOME; still literal"))
    assert process.cwd == "/work"
    assert process.user == OCIUserSpec("1000", "staff")
    assert process.stop_signal == 15
    assert process.bootable
    assert OCIProcessSpec.from_dict(process.to_dict()) == process


@pytest.mark.parametrize("args_escaped", [None, False, True])
def test_linux_args_escaped_accepts_null_or_strict_boolean_without_changing_argv(
    args_escaped: bool | None,
) -> None:
    process = OCIProcessSpec.from_config(
        {
            "ArgsEscaped": args_escaped,
            "Entrypoint": ["/usr/bin/demo", "'already quoted'"],
            "Cmd": ["two words", "line\\nwith-newline", ""],
        }
    )

    assert process.argv == ("/usr/bin/demo", "'already quoted'", "two words", "line\\nwith-newline", "")


def test_linux_args_escaped_missing_true_and_false_have_identical_process_identity() -> None:
    base = {
        "Entrypoint": ["/bin/echo", '"pre-escaped"'],
        "Cmd": ["$HOME; literal", ""],
        "Env": ["MODE=literal"],
        "WorkingDir": "/work",
        "User": "101:202",
        "StopSignal": "SIGUSR1",
    }

    missing = OCIProcessSpec.from_config(base)
    false = OCIProcessSpec.from_config({**base, "ArgsEscaped": False})
    true = OCIProcessSpec.from_config({**base, "ArgsEscaped": True})

    assert missing == false == true
    assert true.argv == ("/bin/echo", '"pre-escaped"', "$HOME; literal", "")


@pytest.mark.parametrize(
    "value,expected",
    [
        ("redis", OCIUserSpec("redis", None)),
        ("redis:staff", OCIUserSpec("redis", "staff")),
        ("1000", OCIUserSpec("1000", None)),
        ("1000:1001", OCIUserSpec("1000", "1001")),
        ("1000:staff", OCIUserSpec("1000", "staff")),
    ],
)
def test_explicit_user_override_accepts_canonical_names_and_numbers(value: str, expected: OCIUserSpec) -> None:
    assert OCIUserSpec.from_override_value(value) == expected


@pytest.mark.parametrize(
    "value",
    [None, "", ":staff", "redis:", "redis:staff:extra", "01", "1000:01", "-1", "bad user", 1000],
)
def test_explicit_user_override_rejects_empty_ambiguous_or_noncanonical_values(value: object) -> None:
    with pytest.raises(ArtifactValidationError):
        OCIUserSpec.from_override_value(value)


@pytest.mark.parametrize("value", ["9" * 5000, f"redis:{'9' * 5000}"])
def test_explicit_user_override_rejects_oversized_user_or_group_cleanly(value: str) -> None:
    with pytest.raises(ArtifactValidationError, match="override is invalid"):
        OCIUserSpec.from_override_value(value)


def test_user_override_changes_only_process_identity() -> None:
    image = OCIProcessSpec(("/init", "--serve"), (("MODE", "prod"),), "/srv", OCIUserSpec("0", "0"), 12)

    effective = image.with_user(OCIUserSpec("redis", "staff"))

    assert effective.user == OCIUserSpec("redis", "staff")
    assert (effective.argv, effective.environment, effective.cwd, effective.stop_signal) == (
        image.argv,
        image.environment,
        image.cwd,
        image.stop_signal,
    )
    assert image.user == OCIUserSpec("0", "0")


def test_empty_process_is_source_valid_but_not_bootable() -> None:
    process = OCIProcessSpec.from_config(None)

    assert process == OCIProcessSpec.empty()
    with pytest.raises(ArtifactValidationError, match="no Entrypoint or Cmd"):
        process.require_bootable()

    with pytest.raises(ArtifactValidationError, match="no Entrypoint or Cmd"):
        OCIProcessSpec(("", "argument"), (), "/", OCIUserSpec("0", "0"), 15).require_bootable()


def test_process_inserts_container_default_path_without_inheriting_host_environment() -> None:
    process = OCIProcessSpec(("demo",), (), "/", OCIUserSpec("0", "0"), 15)

    assert process.environment == (("PATH", OCI_DEFAULT_PATH),)
    assert oci_path_candidates(process) == tuple(f"{directory}/demo" for directory in OCI_DEFAULT_PATH.split(":"))


def test_path_search_preserves_order_empty_entries_and_direct_slash_commands() -> None:
    searched = OCIProcessSpec(("demo",), (("PATH", "/missing::relative"),), "/work", OCIUserSpec("0", "0"), 15)
    direct = OCIProcessSpec(("./demo",), (), "/work", OCIUserSpec("0", "0"), 15)

    assert oci_path_candidates(searched) == ("/missing/demo", "demo", "relative/demo")
    assert oci_path_candidates(direct) == ("./demo",)


def test_path_candidates_preserve_lazy_guest_order_for_late_oversized_component() -> None:
    oversized = "x" * 4096
    process = OCIProcessSpec(("demo",), (("PATH", f"/first:{oversized}"),), "/", OCIUserSpec("0", "0"), 15)

    assert oci_path_candidates(process) == ("/first/demo", f"{oversized}/demo")


def test_image_root_identity_resolution_covers_names_omitted_group_and_numeric_fallback() -> None:
    passwd = b"root:x:0:0:root:/:/bin/false\npalimpsest:x:65534:1234:proof:/:/bin/false\n"
    group = b"root:x:0:\nworkers:x:2345:\n"

    assert resolve_oci_user(OCIUserSpec("palimpsest", None), passwd=passwd, group=None) == (65534, 1234)
    assert resolve_oci_user(OCIUserSpec("palimpsest", "workers"), passwd=passwd, group=group) == (65534, 2345)
    assert resolve_oci_user(OCIUserSpec("9876", None), passwd=passwd, group=None) == (9876, 0)
    assert resolve_oci_user(OCIUserSpec("65534", "3456"), passwd=None, group=None) == (65534, 3456)


def test_numeric_user_with_explicit_group_does_not_consult_passwd() -> None:
    malformed_passwd = b"this-is-not-a-passwd-record\n"

    assert resolve_oci_user(OCIUserSpec("1234", "5678"), passwd=malformed_passwd, group=None) == (1234, 5678)
    assert resolve_oci_user(
        OCIUserSpec("1234", "workers"),
        passwd=malformed_passwd,
        group=b"workers:x:5678:\n",
    ) == (1234, 5678)


def test_account_database_uses_lf_only_record_boundaries_like_the_guest() -> None:
    passwd = b"palimpsest:x:65534:1234:proof\vaccount:/:/bin/false\n"

    assert resolve_oci_user(OCIUserSpec("palimpsest", None), passwd=passwd, group=None) == (65534, 1234)


@pytest.mark.parametrize(
    "user,passwd,group,match",
    [
        (OCIUserSpec("missing", None), b"root:x:0:0:root:/:/bin/false\n", None, "absent"),
        (OCIUserSpec("root", None), b"root:x:0:0:a:/:/x\nroot:x:1:1:b:/:/x\n", None, "ambiguous"),
        (OCIUserSpec("0", "missing"), None, b"root:x:0:\n", "absent"),
        (OCIUserSpec("0", "root"), None, b"root:x:0:\nroot:x:1:\n", "ambiguous"),
        (OCIUserSpec("0", "root"), None, b"root:x:00:\n", "canonical"),
    ],
)
def test_image_root_identity_resolution_rejects_missing_ambiguous_or_malformed_databases(
    user: OCIUserSpec, passwd: bytes | None, group: bytes | None, match: str
) -> None:
    with pytest.raises(ArtifactValidationError, match=match):
        resolve_oci_user(user, passwd=passwd, group=group)


@pytest.mark.parametrize(
    "config,match",
    [
        ({"Entrypoint": "/bin/sh"}, "Entrypoint must be an array"),
        ({"Cmd": ["bad\0arg"]}, r"Cmd\[0\]"),
        ({"Env": ["NO_EQUALS"]}, "must contain"),
        ({"Env": ["A=1", "A=2"]}, "duplicated"),
        ({"WorkingDir": "relative"}, "canonical absolute"),
        ({"User": "01"}, "canonical"),
        ({"User": "root:"}, "user is invalid"),
        ({"StopSignal": "SIGNOPE"}, "unsupported"),
        ({"StopSignal": "0"}, "unsupported"),
        ({"StopSignal": "65"}, "unsupported"),
        ({"StopSignal": "SIGRTMIN+16"}, "unsupported"),
        ({"StopSignal": "SIGRTMAX-15"}, "unsupported"),
        ({"StopSignal": "SIGRTMIN+"}, "unsupported"),
        ({"WorkingDir": False}, "WorkingDir is invalid"),
    ],
)
def test_process_config_rejects_ambiguous_or_unsupported_values(config: dict[str, object], match: str) -> None:
    with pytest.raises(ArtifactValidationError, match=match):
        OCIProcessSpec.from_config(config)


@pytest.mark.parametrize(
    "value,number",
    [
        ("SIGWINCH", 28),  # php:*-apache, wordpress and httpd
        ("winch", 28),
        ("28", 28),
        ("SIGQUIT", 3),
        ("SIGPWR", 30),
        ("SIGRTMIN+3", 37),  # systemd
        ("RTMIN", 34),
        ("SIGRTMIN+15", 49),
        ("SIGRTMAX-14", 50),
        ("SIGRTMAX", 64),
        (None, 15),
    ],
)
def test_stop_signals_use_the_linux_numbers(value: str | None, number: int) -> None:
    process = OCIProcessSpec.from_config({"Cmd": ["/bin/true"], "StopSignal": value})
    assert process.stop_signal == number
    assert OCIProcessSpec.from_dict(process.to_dict()) == process


@pytest.mark.parametrize("args_escaped", [0, 1, 0.0, 1.0, "true", [], {}, ()])
def test_linux_args_escaped_rejects_every_non_boolean_non_null_type(args_escaped: object) -> None:
    with pytest.raises(ArtifactValidationError, match="ArgsEscaped must be a boolean or null"):
        OCIProcessSpec.from_config({"ArgsEscaped": args_escaped})


def test_process_wire_contract_rejects_noncanonical_or_unknown_fields() -> None:
    process = OCIProcessSpec(("/init",), (), "/", OCIUserSpec("0", "0"), 15)
    value = process.to_dict()
    value["cwd"] = "/tmp/../run"
    with pytest.raises(ArtifactValidationError, match="canonical absolute"):
        OCIProcessSpec.from_dict(value)

    value = process.to_dict()
    value["shell"] = True
    with pytest.raises(ArtifactValidationError, match="fields"):
        OCIProcessSpec.from_dict(value)
