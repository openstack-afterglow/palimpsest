from __future__ import annotations

import hashlib
import json
from dataclasses import replace

import pytest

from palimpsest_local import layer_composition as composition
from palimpsest_local.base_migration import PACKAGE_STATE_PREFIXES, Entry
from palimpsest_local.layer_composition import Audience, BaseIdentity, LayerRecord


def _digest(number: int) -> str:
    return f"sha256:{number:064x}"


PUBLIC = Audience("public")
BASE = BaseIdentity(_digest(1), "amd64", "ubuntu", "24.04", PUBLIC)


def _layer(number: int, *entries: Entry, **overrides) -> LayerRecord:
    layer = LayerRecord(
        _digest(number), "amd64", PUBLIC, base=BASE, complete_chain=True, listing=entries, lister_available=True
    )
    return replace(layer, **overrides)


def _check(*layers: LayerRecord, base=BASE, omitted=(), readable=None, order=None):
    store = {layer.digest: layer for layer in (*layers, *omitted)}
    if order is None:
        order = [layer.digest for layer in layers]
    return composition.check(base, order, store, {*store, base.digest} if readable is None else readable)


def _codes(report, severity=None):
    return [finding.code for finding in report.findings if severity is None or finding.severity == severity]


def _file(path: str) -> Entry:
    return Entry(path, "file")


def _whiteout(path: str) -> Entry:
    return Entry(path, whiteout=True)


def _opaque(path: str) -> Entry:
    return Entry(path, "dir", opaque=True)


@pytest.mark.parametrize("release", ["22.04", "24.04", "26.04"])
def test_free_mixing_of_unrelated_layers_on_same_supported_base_is_clean(release):
    base = replace(BASE, os_release=release)
    first = _layer(2, _file("srv/app"), base=base)
    second = _layer(3, _file("srv/worker"), base=base)
    report = _check(first, second, base=base)
    assert report.verdict == "clean"
    assert report.findings == ()
    assert report.audience == PUBLIC
    assert report.stages == composition.Stages("passed", "passed")
    assert report.ordered_digests == (first.digest, second.digest)
    assert "compatible" not in report.canonical_json().decode()


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("digest", None, "base-undeclared"),
        ("digest", "sha256:oops", "base-digest-invalid"),
        ("arch", None, "architecture-undeclared"),
        ("os_family", None, "os-family-undeclared"),
        ("os_release", None, "os-release-undeclared"),
        ("os_family", "debian", "unsupported-os"),
        ("os_release", "20.04", "unsupported-os"),
        ("audience", None, "base-visibility-undeclared"),
        ("audience", Audience("internal"), "base-visibility-undeclared"),
    ],
)
def test_chosen_base_must_be_declared_and_supported(field, value, code):
    base = replace(BASE, **{field: value})
    report = _check(base=base)
    assert report.verdict == "refused"
    assert report.stages.structure == "failed"
    assert _codes(report) == [code]


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("digest", _digest(7), "base-mismatch"),
        ("digest", None, "base-undeclared"),
        ("arch", "arm64", "architecture-mismatch"),
        ("os_family", "debian", "os-family-mismatch"),
        ("os_release", "22.04", "os-release-mismatch"),
        ("os_release", "26.04", "os-release-mismatch"),
        ("os_family", None, "os-family-undeclared"),
        ("os_release", None, "os-release-undeclared"),
    ],
)
def test_layer_base_declaration_must_match_even_when_digest_alone_matches(field, value, code):
    report = _check(_layer(2, base=replace(BASE, **{field: value})))
    assert report.verdict == "refused"
    assert code in _codes(report, "refusal")


@pytest.mark.parametrize(
    "overrides,code",
    [
        ({"arch": None}, "architecture-undeclared"),
        ({"arch": ""}, "architecture-undeclared"),
        ({"arch": "arm64"}, "architecture-mismatch"),
        ({"base": None}, "base-undeclared"),
        ({"complete_chain": False}, "incomplete-chain"),
        ({"parent": _digest(9)}, "incomplete-chain"),
        ({"parent": _digest(2)}, "cyclic-chain"),
        ({"audience": Audience("private")}, "visibility-undeclared"),
        ({"audience": Audience("internal")}, "visibility-undeclared"),
    ],
)
def test_layer_structure_refuses_bad_declarations(overrides, code):
    report = _check(_layer(2, **overrides))
    assert report.verdict == "refused"
    assert report.stages.structure == "failed"
    assert code in _codes(report, "refusal")


def test_chain_cycle_across_layers_is_detected():
    first = _layer(2, parent=_digest(3))
    second = _layer(3, parent=first.digest)
    report = _check(first, omitted=(second,))
    assert report.verdict == "refused"
    assert "cyclic-chain" in _codes(report)
    assert report.audience is None


def test_parent_can_supply_base_identity_and_is_not_in_the_filesystem_comparison():
    path = "opt/app"
    parent = _layer(2, _file(path), lister_available=False)
    child = _layer(3, _file(path), parent=parent.digest, base=None)
    report = _check(child, omitted=(parent,))
    assert report.verdict == "acknowledgement-required"
    assert report.stages.filesystem == "passed"
    assert _codes(report) == ["parent-omitted"]
    assert report.findings[0].related_layer == parent.digest


def test_inherited_base_is_checked_even_when_child_declares_a_different_nearer_base():
    parent = _layer(2, base=replace(BASE, digest=_digest(9)))
    child = _layer(3, parent=parent.digest)
    report = _check(child, omitted=(parent,))
    assert report.verdict == "refused"
    assert report.findings[0].code == "base-mismatch"
    assert report.findings[0].related_layer == parent.digest


def test_parent_in_list_has_no_omission_if_it_precedes_the_child():
    parent = _layer(2)
    child = _layer(3, parent=parent.digest, base=None)
    assert _check(parent, child).verdict == "clean"


@pytest.mark.parametrize("direct", [True, False])
def test_ancestor_after_descendant_refuses_direct_and_transitive_inversion(direct):
    grandparent = _layer(2)
    parent = _layer(3, parent=grandparent.digest)
    child = _layer(4, parent=(grandparent if direct else parent).digest)
    report = _check(child, grandparent, omitted=(parent,))
    assert report.verdict == "refused"
    inversion = report.findings[0]
    assert inversion.code == "order-inversion"
    assert inversion.related_layer == grandparent.digest
    assert _codes(report, "acknowledgement") == ["parent-omitted"]


@pytest.mark.parametrize(
    "requested,readable,code",
    [
        ((_digest(2), _digest(2)), {_digest(1), _digest(2)}, "duplicate-digest"),
        ((_digest(9),), {_digest(1), _digest(9)}, "layer-not-in-store"),
        ((_digest(2),), {_digest(1)}, "unreadable-layer"),
        (("not a digest",), {_digest(1), "not a digest"}, "layer-digest-invalid"),
    ],
)
def test_ordered_references_and_read_access_fail_closed(requested, readable, code):
    report = _check(_layer(2), order=requested, readable=readable)
    assert report.verdict == "refused"
    assert _codes(report) == [code]


def test_unreadable_layers_and_ancestors_do_not_expose_metadata_or_paths():
    secret_audience = Audience("private", owner="private-principal", project="private-project")
    parent = _layer(2, _file("etc/machine-id"), audience=secret_audience, arch="riscv64")
    child = _layer(3, parent=parent.digest)
    for report in (
        _check(parent, child, readable={BASE.digest, child.digest}),
        _check(child, omitted=(parent,), readable={BASE.digest, child.digest}),
    ):
        assert report.verdict == "refused"
        assert report.audience is None
        assert set(_codes(report, "refusal")) == {"unreadable-layer"}
        for secret in (b"private-principal", b"private-project", b"etc/machine-id", b"riscv64"):
            assert secret not in report.canonical_json()


@pytest.mark.parametrize(
    "left,right,result",
    [
        (PUBLIC, PUBLIC, PUBLIC),
        (PUBLIC, Audience("internal", project="a"), Audience("internal", project="a")),
        (PUBLIC, Audience("private", owner="alice"), Audience("private", owner="alice")),
        (Audience("internal", project="a"), Audience("internal", project="a"), Audience("internal", project="a")),
        (Audience("internal", project="a"), Audience("internal", project="b"), None),
        (Audience("private", owner="alice"), Audience("private", owner="bob"), None),
        (Audience("private", owner="alice"), Audience("private", owner="alice"), Audience("private", owner="alice")),
        (
            Audience("private", owner="alice", project="a"),
            Audience("internal", project="a"),
            Audience("private", owner="alice", project="a"),
        ),
        (Audience("private", owner="alice", project="b"), Audience("internal", project="a"), None),
        (Audience("private", owner="alice"), Audience("internal", project="a"), None),
    ],
)
def test_visibility_intersection_never_widens_either_source(left, right, result):
    first, second = _layer(2, audience=left), _layer(3, audience=right)
    for report in (_check(first, second), _check(second, first)):
        assert report.audience == result
        assert report.verdict == ("refused" if result is None else "clean")
        assert _codes(report) == (["empty-audience-intersection"] if result is None else [])


@pytest.mark.parametrize(
    "digest,code",
    [
        (BASE.digest, "unreadable-base"),
        (None, "base-undeclared"),
        ("", "base-undeclared"),
        ("invalid", "base-digest-invalid"),
    ],
)
def test_unavailable_base_is_refused_without_exposing_metadata(digest, code):
    base = BaseIdentity(
        digest, "secret-arch", "secret-family", "secret-release", Audience("private", owner="secret-owner")
    )
    layer = _layer(2)
    readable = {layer.digest}
    report = _check(layer, base=base, readable=readable)
    revised = _check(layer, base=replace(BASE, digest=digest), readable=readable)
    assert report.verdict == "refused"
    assert _codes(report) == [code]
    assert report.audience is None
    assert report.base == BaseIdentity(BASE.digest if code == "unreadable-base" else None, None, None, None, None)
    assert report.canonical_json() == revised.canonical_json()


def test_chosen_base_restricts_the_audience_of_listed_layers_and_omitted_ancestors():
    restricted = Audience("private", owner="alice", project="a")
    base = replace(BASE, audience=restricted)
    parent = _layer(2, audience=Audience("internal", project="a"))
    child = _layer(3, parent=parent.digest)
    assert _check(child, omitted=(parent,), base=base).audience == restricted
    other_parent = replace(parent, audience=Audience("internal", project="b"))
    report = _check(child, omitted=(other_parent,), base=base)
    assert report.verdict == "refused"
    assert report.audience is None
    assert _codes(report, "refusal") == ["empty-audience-intersection"]


def test_visibility_includes_transitive_unlisted_ancestors():
    restricted = Audience("private", owner="alice")
    grandparent = _layer(2, audience=restricted)
    parent = _layer(3, parent=grandparent.digest)
    child = _layer(4, parent=parent.digest)
    result = _check(child, omitted=(parent, grandparent))
    assert result.audience == restricted
    assert result.verdict == "acknowledgement-required"
    incompatible = _layer(5, audience=Audience("private", owner="bob"))
    assert _codes(_check(child, incompatible, omitted=(parent, grandparent)), "refusal") == [
        "empty-audience-intersection"
    ]


@pytest.mark.parametrize(
    "entries,available", [((), False), ((_file("a"), _file("a")), True), ((_file("a"), _file("a/b")), True)]
)
def test_missing_or_invalid_listing_refuses_instead_of_acknowledging(entries, available):
    report = _check(_layer(2, *entries, lister_available=available))
    assert report.verdict == "refused"
    assert _codes(report) == ["filesystem-unverified"]
    assert report.stages.structure == "passed"
    assert report.stages.filesystem == "unverified"


@pytest.mark.parametrize(
    "earlier,later,conflict",
    [
        (_file("opt/a"), _file("opt/a"), True),
        (_file("opt/a"), Entry("opt/a", "symlink", link="b"), True),
        (_file("opt/a"), _file("opt/b"), False),
        (_file("opt/a/held"), _file("opt/a"), True),
        (_file("opt/a/held"), Entry("opt/a", "symlink", link="b"), True),
        (_file("opt/a/held"), Entry("opt/a", "dir"), False),
        (Entry("opt/a", "dir"), _file("opt/a"), True),
        (_file("opt/a"), Entry("opt/a", "dir"), True),
        (_file("opt/ab/held"), _whiteout("opt/a"), False),
        (_file("opt/a/held"), _whiteout("opt/a"), True),
        (_file("opt/a/held"), _opaque("opt/a"), True),
        (_file("opt/a"), _whiteout("opt/a"), True),
        (Entry("opt/a", "dir"), _opaque("opt/a"), True),
        (_whiteout("opt/a"), _whiteout("opt/a"), False),
        (_opaque("opt/a"), _whiteout("opt/a"), False),
        (_whiteout("opt/a"), _opaque("opt/a"), False),
        (_opaque("opt/a"), _opaque("opt/a"), False),
        (_whiteout("opt/a"), _file("opt/a"), False),
        (_opaque("opt/a"), Entry("opt/a", "dir"), True),
        (_whiteout("opt/a/child"), _opaque("opt/a"), False),
        (_file("var/lib/cloud/instance"), _whiteout("var/lib/cloud"), True),
        (_file(".palimpsest/state"), _opaque(".palimpsest"), True),
    ],
)
def test_revision_four_ordinary_path_conflicts(earlier, later, conflict):
    lower, upper = _layer(2, earlier), _layer(3, later)
    report = _check(lower, upper)
    assert report.verdict == ("acknowledgement-required" if conflict else "clean")
    assert _codes(report) == (["path-conflict"] if conflict else [])
    if conflict:
        finding = report.findings[0]
        assert finding.layer_index == 1
        assert finding.layer == upper.digest
        assert finding.related_layer == lower.digest
        assert finding.path == later.path
        assert finding.entry_kind == ("whiteout" if later.whiteout else "opaque" if later.opaque else later.kind)
        assert finding.earlier_path == earlier.path


@pytest.mark.parametrize("count", [2, 3])
def test_identical_plain_directories_merge_without_acknowledgement(count):
    directory = Entry("opt/python", "dir", mode=0o755, uid=1000, gid=100, xattrs=_digest(100))
    layers = [_layer(n, directory, _file(f"opt/python/package{n}")) for n in range(2, 2 + count)]
    report = _check(*layers)
    assert report.verdict == "clean"
    assert not report.findings


@pytest.mark.parametrize("change", [{"mode": 0o700}, {"uid": 1001}, {"gid": 101}, {"xattrs": _digest(101)}])
def test_plain_directories_compare_against_the_topmost_attributes(change):
    original = Entry("opt/python", "dir", mode=0o755, uid=1000, gid=100, xattrs=_digest(100))
    changed = replace(original, **change)
    lower, middle, upper = _layer(2, original), _layer(3, changed), _layer(4, changed)
    report = _check(lower, middle, upper)
    assert _codes(report) == ["path-conflict"]
    assert report.findings[0].layer == middle.digest
    assert report.findings[0].related_layer == lower.digest
    reverted = _check(lower, middle, _layer(4, original))
    assert _codes(reverted) == ["path-conflict", "path-conflict"]
    assert reverted.findings[1].related_layer == middle.digest


def test_directories_with_unknown_xattrs_never_merge_silently():
    directory = Entry("opt/python", "dir", mode=0o755, uid=1000, gid=100, xattrs=None)
    report = _check(_layer(2, directory), _layer(3, directory))
    assert report.verdict == "acknowledgement-required"
    assert set(_codes(report)) == {"path-conflict"}


def test_plain_directory_merge_does_not_suppress_package_state_overlap():
    directory = Entry("var/lib/dpkg/updates", "dir", mode=0o755, xattrs=_digest(100))
    report = _check(_layer(2, directory), _layer(3, directory))
    assert report.verdict == "acknowledgement-required"
    assert _codes(report) == ["package_state_conflict"]
    assert report.findings[0].package_state_prefix == "var/lib/dpkg"


def test_directory_below_opaque_parent_does_not_merge_lower_children():
    directory = Entry("srv/app", "dir")
    report = _check(_layer(2, directory, _file("srv/app/old")), _layer(3, _opaque("srv"), directory))
    assert [finding.path for finding in report.findings] == ["srv", "srv/app"]


def test_repeated_hiding_is_idempotent_after_removing_earlier_content():
    lower = _layer(2, _file("opt/data/a"), _file("opt/data/b"))
    first_hide = _layer(3, _opaque("opt/data"))
    second_hide = _layer(4, _whiteout("opt/data"))
    report = _check(lower, first_hide, second_hide)
    assert _codes(report) == ["path-conflict"]
    assert report.findings[0].layer == first_hide.digest
    assert report.findings[0].earlier_path == "opt/data/a"


def test_opaque_directory_keeps_its_own_children_without_an_intralayer_conflict():
    lower = _layer(2, _opaque("opt/data"), _file("opt/data/new"))
    assert _check(lower).verdict == "clean"
    report = _check(lower, _layer(3, _whiteout("opt/data")))
    assert _codes(report) == ["path-conflict"]
    assert report.findings[0].earlier_path == "opt/data/new"


@pytest.mark.parametrize("kind,link", [("file", ""), ("symlink", "target"), ("char", "1:3")])
@pytest.mark.parametrize("make_child", [_file, _opaque, _whiteout])
def test_later_entries_cannot_traverse_a_held_non_directory_ancestor(kind, link, make_child):
    lower = _layer(2, Entry("srv/app", kind, link=link))
    upper = _layer(3, make_child("srv/app/nested/data"))
    report = _check(lower, upper)
    assert report.verdict == "refused"
    assert report.stages.filesystem == "failed"
    assert _codes(report) == ["ancestor-not-directory"]
    finding = report.findings[0]
    assert finding.earlier_path == "srv/app"
    assert finding.earlier_kind == kind
    assert finding.related_layer == lower.digest
    assert not composition.verify_acknowledgement(
        report, composition.acknowledgement_digest(report.ordered_digests, report.digest)
    )


def test_explicit_directory_replacement_allows_its_own_children():
    lower = _layer(2, _file("srv/app"))
    upper = _layer(3, Entry("srv/app", "dir"), _file("srv/app/nested/data"))
    report = _check(lower, upper)
    assert report.verdict == "acknowledgement-required"
    assert _codes(report) == ["path-conflict"]


@pytest.mark.parametrize(
    "lower,opaque,upper,codes",
    [
        (_file("srv/app"), _opaque("srv"), _file("srv/app/x"), ["path-conflict"]),
        (Entry("srv/app", "symlink", link="target"), _opaque("srv"), _whiteout("srv/app/x"), ["path-conflict"]),
        (Entry("etc/ssh/conf.d", "symlink", link="target"), _opaque("etc"), _file("etc/ssh/conf.d/a"), []),
        (_file("etc/ssh/conf.d"), _opaque("etc"), _file("etc/ssh/ssh_host_rsa_key"), ["identity-restoration"]),
    ],
)
def test_own_opaque_ancestor_hides_lower_non_directories_without_exempting_identity_restore(
    lower, opaque, upper, codes
):
    report = _check(_layer(2, lower), _layer(3, opaque, upper))
    assert _codes(report) == codes
    assert (report.verdict == "refused") == (codes == ["identity-restoration"])


@pytest.mark.parametrize(
    "path",
    [
        "etc/machine-id",
        "var/lib/dbus/machine-id",
        "etc/ssh/ssh_host_rsa_key",
        "var/lib/NetworkManager/active.lease/child",
        "var/lib/dhcp/deep/misc",
        "var/lib/dhclient/deep/dhclient.leases",
        "custom/location/authorized_keys",
        "custom/location/authorized_keys2/arbitrary-child",
    ],
)
def test_entry_at_or_below_protected_identity_is_hard_refused_even_after_hide(path):
    restored = _layer(3, _file(path), _file("opt/app"))
    alone = _check(restored)
    together = _check(_layer(2, _whiteout(path), _file("opt/app")), restored)
    for report in (alone, together):
        assert report.verdict == "refused"
        assert report.stages.filesystem == "failed"
        assert _codes(report, "refusal") == ["identity-restoration"]
        assert report.findings[0].path == path
        assert not composition.verify_acknowledgement(
            report, composition.acknowledgement_digest(report.ordered_digests, report.digest)
        )
    assert _codes(together, "acknowledgement") == ["path-conflict"]


def test_identity_refusal_overrides_same_path_conflict():
    report = _check(_layer(2, _file("etc/machine-id")), _layer(3, _file("etc/machine-id")))
    assert _codes(report) == ["identity-restoration", "identity-restoration"]


@pytest.mark.parametrize("hide", [_whiteout, _opaque])
@pytest.mark.parametrize(
    "path,held",
    [
        ("etc/hostname", "etc/hostname"),
        ("etc/resolv.conf", "etc/resolv.conf"),
        ("etc", "etc/passwd"),
        ("etc/ssh", "etc/ssh/sshd_config"),
        ("var/lib/dhcp", "var/lib/dhcp"),
        ("var/lib/NetworkManager", "var/lib/NetworkManager/state"),
    ],
)
def test_identity_hide_does_not_need_ack_even_when_lower_path_exists(hide, path, held):
    report = _check(_layer(2, _file(held)), _layer(3, hide(path)))
    assert report.verdict == "clean"
    assert not report.findings


def test_opaque_directory_above_a_listed_key_marker_does_not_gain_an_identity_exemption():
    lower = _layer(2, _file("srv/app/data"))
    upper = _layer(3, _opaque("srv"), _whiteout("srv/authorized_keys"))
    report = _check(lower, upper)
    assert report.verdict == "acknowledgement-required"
    assert _codes(report) == ["path-conflict"]
    assert report.findings[0].path == "srv"
    assert report.findings[0].earlier_path == "srv/app/data"


@pytest.mark.parametrize("root", [".palimpsest", "var/lib/cloud"])
@pytest.mark.parametrize("suffix", ["", "/x"])
def test_capture_only_paths_are_ordinary_hide_targets(root, suffix):
    target = root + suffix
    lower = _layer(2, _file(target + "/state"), _whiteout(target + "/authorized_keys"))
    assert _codes(_check(lower, _layer(3, _whiteout(target)))) == ["path-conflict"]


@pytest.mark.parametrize("path", ["etc/hostname", "etc/resolv.conf"])
def test_hostname_and_resolver_are_findings_only_for_ordinary_conflicts(path):
    first, second = _layer(2, _file(path)), _layer(3, _file(path))
    assert _check(first).verdict == "clean"
    report = _check(first, second)
    assert report.verdict == "acknowledgement-required"
    assert _codes(report) == ["path-conflict"]
    assert _codes(_check(first, _layer(4, _whiteout(path)), second)) == ["path-conflict"]


@pytest.mark.parametrize("prefix", PACKAGE_STATE_PREFIXES)
def test_package_overlap_counts_idempotent_whiteouts_for_every_package_prefix(prefix):
    path = prefix + "/state"
    first, second = _layer(2, _whiteout(path)), _layer(3, _whiteout(path))
    assert _check(first).verdict == "clean"
    report = _check(first, second)
    assert report.verdict == "acknowledgement-required"
    assert _codes(report) == ["package_state_conflict"]
    assert report.findings[0].path == path
    assert report.findings[0].entry_kind == report.findings[0].earlier_kind == "whiteout"
    assert report.findings[0].package_state_prefix == prefix
    assert report.package_state_conflict_count == 1
    assert "topmost layer" in report.package_state_policy
    assert "not merged or reconciled" in report.package_state_policy
    assert "consistency is unverified" in report.package_state_policy


@pytest.mark.parametrize(
    "earlier,later,prefix,ordinary_conflict",
    [
        (_opaque("var/lib/dpkg"), _opaque("var/lib/dpkg"), "var/lib/dpkg", False),
        (_file("var/lib/dpkg/status"), _file("var/lib/dpkg/status"), "var/lib/dpkg", True),
        (_file("var/lib/dpkg/status"), _file("var/lib/dpkg/info/b.list"), "var/lib/dpkg", False),
        (_file("var/lib/apt/lists/a"), _file("var/lib/apt/lists/b"), "var/lib/apt", False),
        (_file("var/lib/dpkg/status"), _whiteout("var/lib/dpkg"), "var/lib/dpkg", True),
        (_file("var/lib/dpkg/status"), _opaque("var/lib/dpkg"), "var/lib/dpkg", True),
        (_whiteout("var/lib/dpkg"), _file("var/lib/dpkg/status"), "var/lib/dpkg", False),
        (_file("var/lib/dpkg/status"), _whiteout("var/lib"), "var/lib/dpkg", False),
        (_opaque("var/lib"), _file("var/lib/dpkg/status"), "var/lib/dpkg", False),
        (_file("var/lib/dpkg/status"), Entry("var/lib", "symlink", link="target"), "var/lib/dpkg", True),
        (_whiteout("var/cache/apt/x"), Entry("var/cache", "symlink", link="target"), "var/cache/apt", False),
    ],
)
def test_package_overlap_groups_by_prefix_including_hides(earlier, later, prefix, ordinary_conflict):
    first, second = _layer(2, earlier), _layer(3, later)
    report = _check(first, second)
    assert report.verdict == "acknowledgement-required"
    assert report.package_state_conflict_count == 1
    assert _codes(report).count("path-conflict") == ordinary_conflict
    finding = next(finding for finding in report.findings if finding.code == "package_state_conflict")
    assert finding.package_state_prefix == prefix
    assert finding.earlier_path == earlier.path
    assert finding.path == later.path


def test_package_overlap_reports_one_finding_per_group_regardless_of_layers_and_paths():
    first = _layer(2, _file("var/lib/dpkg/status"), _file("var/lib/dpkg/info/a"), _file("var/lib/apt/lists/a"))
    second = _layer(3, _file("var/lib/dpkg/info/b"), _file("var/lib/dpkg/info/c"), _file("var/lib/apt/lists/b"))
    third = _layer(4, _file("var/lib/dpkg/info/d"), _file("var/lib/apt/lists/c"))
    assert _check(first).verdict == "clean"
    report = _check(first, second, third)
    assert report.package_state_conflict_count == report.acknowledgement_count == 2
    assert _codes(report) == ["package_state_conflict", "package_state_conflict"]
    assert [finding.package_state_prefix for finding in report.findings] == ["var/lib/apt", "var/lib/dpkg"]


def test_package_prefix_requires_a_path_component_boundary():
    outside = "var/lib/dpkg-copy/status"
    assert _codes(_check(_layer(2, _whiteout(outside)), _layer(3, _whiteout(outside)))) == []


def test_report_bytes_digest_and_findings_are_canonical_across_mapping_and_listing_order():
    first = _layer(2, _file("opt/🍎"), _file("opt/a"))
    second = _layer(3, _file("opt/🍎"), _whiteout("opt/a"), parent=first.digest)
    shuffled = tuple(replace(layer, listing=tuple(reversed(layer.listing))) for layer in (first, second))
    store = {layer.digest: layer for layer in reversed(shuffled)}
    result = _check(first, second)
    other = composition.check(BASE, [first.digest, second.digest], store, {*store, BASE.digest})
    raw = result.canonical_json()
    assert raw == other.canonical_json()
    assert result.digest == other.digest == "sha256:" + hashlib.sha256(raw).hexdigest()
    assert [finding.path for finding in result.findings] == ["opt/a", "opt/🍎"]
    assert b"\\ud83c\\udf4e" in raw
    report = json.loads(raw)
    assert report["schema"] == composition.SCHEMA == "palimpsest.layer-composition-check.v1"
    assert report["base"] == {
        "arch": "amd64",
        "audience": {"owner": None, "project": None, "visibility": "public"},
        "digest": BASE.digest,
        "os_family": "ubuntu",
        "os_release": "24.04",
    }
    assert report["stages"] == {
        "structure": "passed",
        "filesystem": "passed",
        "distribution_abi": "unverified",
        "kernel_device": "unverified",
        "smoke_test": "unverified",
    }
    assert raw == json.dumps(report, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def test_acknowledgement_binds_order_report_and_only_risk_findings():
    first, second = _layer(2, _file("opt/data")), _layer(3, _file("opt/data"))
    report = _check(first, second)
    digest = composition.acknowledgement_digest(report.ordered_digests, report.digest)
    expected = _digest(1)
    binding_json = json.dumps(
        {"ordered_digests": [first.digest, second.digest], "report_digest": report.digest},
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    assert digest == "sha256:" + hashlib.sha256(binding_json).hexdigest()
    assert composition.verify_acknowledgement(report, digest)
    assert digest != composition.acknowledgement_digest(report.ordered_digests[::-1], report.digest)
    assert digest != composition.acknowledgement_digest(report.ordered_digests, expected)
    for supplied in (None, "ü", expected):
        assert not composition.verify_acknowledgement(report, supplied)
    assert not composition.verify_acknowledgement(_check(second, first), digest)
    assert not composition.verify_acknowledgement(
        _check(first, replace(second, listing=(_whiteout("opt/data"),))), digest
    )
    clean = _check(first)
    clean_digest = composition.acknowledgement_digest(clean.ordered_digests, clean.digest)
    assert not composition.verify_acknowledgement(clean, clean_digest)


def test_findings_bound_keeps_refusals_and_binds_even_omitted_details(monkeypatch):
    monkeypatch.setattr(composition, "MAX_FINDINGS", 2)
    lower = _layer(2, *(_file("aaa/" + name) for name in ("a", "b", "c", "d")))
    upper = _layer(3, *(_file("aaa/" + name) for name in ("a", "b", "c")))
    report = _check(lower, upper)
    assert report.verdict == "acknowledgement-required"
    assert report.findings_truncated
    assert report.acknowledgement_count == 3
    assert [finding.path for finding in report.findings] == ["aaa/a", "aaa/b"]
    changed_tail = _check(lower, replace(upper, listing=(*upper.listing[:2], _file("aaa/d"))))
    assert changed_tail.findings == report.findings
    assert changed_tail.refusal_count == report.refusal_count == 0
    assert changed_tail.acknowledgement_count == report.acknowledgement_count
    assert changed_tail.digest != report.digest
    with_refusal = _check(lower, upper, _layer(4, _file("etc/machine-id")))
    assert with_refusal.verdict == "refused"
    assert with_refusal.findings_truncated
    assert with_refusal.refusal_count == 1
    assert with_refusal.acknowledgement_count == 3
    assert [finding.path for finding in with_refusal.findings] == ["etc/machine-id", "aaa/a"]


def test_findings_bound_holds_for_refusals_alone():
    total = composition.MAX_FINDINGS + 1
    entries = tuple(reversed([_file(f"var/lib/dhcp/{index:06}") for index in range(total)]))
    report = _check(_layer(2, *entries))
    assert report.verdict == "refused"
    assert report.refusal_count == total
    assert report.acknowledgement_count == 0
    assert len(report.findings) == composition.MAX_FINDINGS
    assert report.findings_truncated
    assert report.findings[0].path == "var/lib/dhcp/000000"
