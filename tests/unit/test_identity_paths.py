from __future__ import annotations

from itertools import product

import pytest

from palimpsest_local import oci_capture
from palimpsest_local.identity_paths import (
    BOUND_IDENTITY_PATHS,
    IDENTITY_GLOBS,
    classify_identity_path,
    covers_identity_path,
    is_authorized_keys_path,
    is_identity_path,
    matches_identity_globs,
)


@pytest.mark.parametrize(
    "path,classification,glob",
    [
        ("etc/machine-id", "refused", False),
        ("etc/machine-id/child", "refused", False),
        ("var/lib/dbus/machine-id", "refused", False),
        ("etc/hostname", "finding", False),
        ("etc/resolv.conf/child", "finding", False),
        ("etc/ssh/ssh_host_ed25519_key", "refused", True),
        ("etc/ssh/ssh_host_rsa_key.pub/data", "refused", True),
        ("var/lib/dhcp/deep/data", "refused", True),
        ("var/lib/dhclient/deep/dhclient.leases", "refused", True),
        ("var/lib/NetworkManager/nested/active.lease12", "refused", True),
        ("var/lib/NetworkManager/nested.lease/ordinary/child", "refused", True),
        ("app/authorized_keys", "refused", False),
        ("custom/home/authorized_keys2/child", "refused", False),
        ("etc/hostname-custom", None, False),
        ("etc/ssh/sshd_config", None, False),
        ("etc/ssh/SSH_HOST_KEY", None, False),
        ("var/lib/dhcp", None, False),
        ("var/lib/dhcp-cache/deep/x", None, False),
        ("var/lib/NetworkManager/nested/state", None, False),
        ("app/authorized_keys3", None, False),
        (".palimpsest/state", None, False),
        ("var/lib/cloud/instance", None, False),
    ],
)
def test_identity_classification_and_capture_glob_semantics(path, classification, glob):
    assert classify_identity_path(path) == classification
    assert is_identity_path(path) is (classification is not None)
    assert matches_identity_globs(path) is glob


@pytest.mark.parametrize("path", ["etc", "etc/ssh", "var/lib", "var/lib/dhcp", "var/lib/dhclient", "var/lib/dbus"])
def test_directories_above_fixed_identity_paths_only_match_for_hiding(path):
    assert covers_identity_path(path)
    assert not is_identity_path(path)


@pytest.mark.parametrize("path", ["etc/ssl", "var/lib/cloud", ".palimpsest", "home/user/.ssh"])
def test_paths_without_a_fixed_identity_below_are_not_exempt_by_themselves(path):
    assert not covers_identity_path(path)


def test_capture_is_the_single_source_of_identity_patterns():
    assert IDENTITY_GLOBS is oci_capture._IDENTITY_GLOBS
    assert BOUND_IDENTITY_PATHS is oci_capture._BOUND_IDENTITY_PATHS


def test_composition_glob_matcher_does_not_drift_from_capture():
    # Exercise the raw matcher too: capture normalizes in its public entry points,
    # not in _is_mandatory. These cases pin boundary and wildcard behavior.
    prefixes = ("", "/", "./", "outer/")
    insertion = ("", "x", ".leases", "x/y", "x//y", "x\n/y", "é", "\udcff", "[*]", "../", "\0")
    suffixes = ("", "/", "/child", "/child/leaf", "x", "\n")
    for prefix, pattern, middle, suffix in product(prefixes, IDENTITY_GLOBS, insertion, suffixes):
        path = prefix + pattern.replace("*", middle) + suffix
        assert matches_identity_globs(path) == oci_capture._is_mandatory(path, ()), repr(path)
    for path in ("", "etc/ssh", "etc/ssh/sshd_config", "etc/ssh/SSH_HOST_KEY", "var/lib/dhcp-copy/old.lease"):
        assert not matches_identity_globs(path)
        assert not oci_capture._is_mandatory(path, ())


@pytest.mark.parametrize(
    "path,classification",
    [
        ("etc/machine-id", "refused"),
        ("var/lib/dbus/machine-id", "refused"),
        ("etc/hostname", "finding"),
        ("etc/resolv.conf", "finding"),
    ],
)
def test_bound_paths_use_provenance_in_capture_but_not_in_composition(path, classification):
    assert not oci_capture._is_mandatory(path, ())
    assert oci_capture._is_mandatory(path, (path,))
    assert classify_identity_path(path) == classification
    assert classify_identity_path(path + "/child") == classification


@pytest.mark.parametrize("basename", ["authorized_keys", "authorized_keys2"])
def test_capture_requires_key_provenance_but_composition_refuses_by_path(basename):
    path = "custom/home/" + basename
    assert is_authorized_keys_path(path)
    assert not is_authorized_keys_path(path + "/child")
    with pytest.raises(oci_capture.CaptureError, match="capture-provenance"):
        oci_capture._is_mandatory(path, ())
    assert oci_capture._is_mandatory(path, (), injected_keys=(path,))
    assert not oci_capture._is_mandatory(path, (), user_keys=(path,))
    assert classify_identity_path(path) == classify_identity_path(path + "/child") == "refused"


@pytest.mark.parametrize("path", [".palimpsest/state", "var/lib/cloud/instance"])
def test_capture_only_paths_are_outside_composition_identity(path):
    assert oci_capture._is_mandatory(path, ())
    assert classify_identity_path(path) is None
