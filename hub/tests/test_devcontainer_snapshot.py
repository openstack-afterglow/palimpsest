"""Devcontainer discovery refuses unsafe paths before context custody begins."""

import tarfile

import pytest

from palimpsest_hub.services.devcontainer import DevcontainerError
from palimpsest_hub.services.git_context import ContextError
from palimpsest_hub.services.git_staging import _prepare_devcontainer

CONFIG = '{"build":{"dockerfile":"${localWorkspaceFolder}/Dockerfile","context":"${localWorkspaceFolder}"}}'


def setup_snapshot(tmp_path, paths):
    root = tmp_path / "checkout"
    root.mkdir()
    for path in paths:
        item = root / path
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_text(CONFIG)
    (root / "Dockerfile").write_text("FROM scratch\n")
    return root


def stage(root, selector=None):
    return _prepare_devcontainer(root, selector, root.parent / "staged.tar", 100, 1024 * 1024)


def test_selects_first_primary_then_explicit_override_and_omits_all_candidates(tmp_path):
    paths = (".devcontainer/devcontainer.json", ".devcontainer.json", ".devcontainer/one/devcontainer.json")
    root = setup_snapshot(tmp_path, paths)
    _, digest, _, profile, _ = stage(root)
    assert profile["selected_path"] == paths[0]
    _, same_digest, _, profile, _ = stage(root, paths[-1])
    assert profile["selected_path"] == paths[-1] and digest == same_digest
    with tarfile.open(root.parent / "staged.tar") as context:
        assert not any(path in context.getnames() for path in paths)


def test_ambiguity_missing_and_no_fallback_on_malformed_configs(tmp_path):
    paths = (".devcontainer/a/devcontainer.json", ".devcontainer/b/devcontainer.json")
    root = setup_snapshot(tmp_path, paths)
    with pytest.raises(DevcontainerError) as err:
        stage(root)
    assert err.value.detail["code"] == "devcontainer_ambiguous"
    with pytest.raises(DevcontainerError) as err:
        stage(root, ".devcontainer/c/devcontainer.json")
    assert err.value.detail["code"] == "devcontainer_missing"
    (root / ".devcontainer.json").write_text(CONFIG)
    assert stage(root)[3]["selected_path"] == ".devcontainer.json"
    (root / ".devcontainer/devcontainer.json").write_text("invalid")
    with pytest.raises(DevcontainerError) as err:
        stage(root)
    assert err.value.detail["code"] == "devcontainer_invalid"


@pytest.mark.parametrize(
    "leaf", (".devcontainer/devcontainer.json", "Dockerfile", "Dockerfile.dockerignore", ".plmignore")
)
def test_snapshot_never_follows_a_selected_input_symlink(tmp_path, leaf):
    root = setup_snapshot(tmp_path, (".devcontainer/devcontainer.json",))
    path = root / leaf
    path.unlink(missing_ok=True)
    (root / "regular").write_text(CONFIG)
    path.symlink_to(root / "regular")
    with pytest.raises(DevcontainerError) as err:
        stage(root)
    assert err.value.detail["code"] == "devcontainer_invalid"


def test_snapshot_refuses_symlinked_parent_and_case_mismatch(tmp_path):
    root = setup_snapshot(tmp_path, ("alternate/devcontainer.json",))
    parent = root / ".devcontainer"
    parent.symlink_to("alternate")
    with pytest.raises(DevcontainerError):
        stage(root)
    parent.unlink()
    (root / ".Devcontainer.json").write_text(CONFIG)
    with pytest.raises(DevcontainerError, match="exact checkout case"):
        stage(root, ".devcontainer.json")


@pytest.mark.parametrize("target", (".devcontainer.json", "private/file"))
def test_context_symlinks_cannot_reintroduce_excluded_inputs(tmp_path, target):
    root = setup_snapshot(tmp_path, (".devcontainer.json", "private/file"))
    (root / ".plmignore").write_text("private\n")
    (root / "link").symlink_to(target)
    with pytest.raises(ContextError, match="excluded input"):
        stage(root)


@pytest.mark.parametrize("unsupported", ("!target\n", "**/target\n"))
def test_combined_ignore_rules_refuse_unsupported_syntax(tmp_path, unsupported):
    root = setup_snapshot(tmp_path, (".devcontainer.json",))
    (root / ".dockerignore").write_text("valid\n")
    (root / ".plmignore").write_text(unsupported)
    with pytest.raises(DevcontainerError, match="Invalid context ignore rules"):
        stage(root)
