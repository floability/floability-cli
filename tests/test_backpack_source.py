from __future__ import annotations

import os
import shutil
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from floability import backpack_source
from floability.instance_lock_manager import release_instance_lock
from floability.ops.run import _is_new_instance_required, _prepare_new_instance

URL = "https://github.com/floability-hub/matrix-multiplication.git"
HUB = "hub:matrix-multiplication"


def _git(directory: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(directory), *args], check=True)


@pytest.fixture
def remote_repo(tmp_path, monkeypatch):
    if shutil.which("git") is None:
        pytest.skip("Git is required for checkout tests")

    # Use real Git but redirect exactly this HTTPS URL to a local fixture.
    remote = tmp_path / "upstream"
    remote.mkdir()
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", f"url.{remote.as_uri()}.insteadOf")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", URL)

    _git(remote, "init", "--quiet")
    _git(remote, "config", "user.name", "Floability Test")
    _git(remote, "config", "user.email", "floability-test@example.com")

    (remote / "workflow").mkdir()
    (remote / "workflow" / "main.py").write_text("print('hello')\n")
    (remote / "software").mkdir()
    (remote / "software" / "environment.yml").write_text(
        "name: test\ndependencies:\n  - python=3.12\n"
    )
    _git(remote, "add", ".")
    _git(remote, "commit", "--quiet", "-m", "Initial backpack")
    return remote


def test_url_clones_to_owner_namespace_and_hub_reuses_local_edits(
    tmp_path, remote_repo
):
    base = tmp_path / "base"
    checkout = base / "backpacks" / "floability-hub" / "matrix-multiplication"

    resolved = backpack_source.resolve_backpack_source(
        URL.removesuffix(".git") + "/", base_dir=str(base)
    )
    assert resolved == str(checkout)
    main = checkout / "workflow" / "main.py"
    assert main.read_text() == "print('hello')\n"

    main.write_text("print('local edit')\n")
    (remote_repo / "new-file").touch()
    _git(remote_repo, "add", "new-file")
    _git(remote_repo, "commit", "--quiet", "-m", "Update upstream")

    assert backpack_source.resolve_backpack_source(HUB, base_dir=str(base)) == resolved
    assert main.read_text() == "print('local edit')\n"
    assert not (checkout / "new-file").exists()


def test_clone_to_is_exact_and_normal_preflight_uses_checkout(
    tmp_path, monkeypatch, remote_repo
):
    monkeypatch.chdir(tmp_path)
    checkout = tmp_path / "tutorial examples" / "my matrix"
    args = Namespace(
        backpack=HUB,
        clone_to="tutorial examples/my matrix",
        base_dir=str(tmp_path / "base"),
        manager_name="test-manager",
    )

    ctx = _prepare_new_instance(args, "execute")
    try:
        assert args.backpack == str(checkout)
        assert not (tmp_path / "base" / "backpacks").exists()
        assert ctx.entrypoint_path == ctx.workflow_dir / "main.py"
        assert ctx.entrypoint_path.read_text() == "print('hello')\n"
    finally:
        release_instance_lock(ctx.root)


def test_existing_checkout_with_wrong_origin_is_not_changed(tmp_path, remote_repo):
    checkout = tmp_path / "checkout"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    _git(
        checkout,
        "remote",
        "set-url",
        "origin",
        "https://github.com/elsewhere/matrix.git",
    )

    with pytest.raises(ValueError, match="already exists and is not a checkout"):
        backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))

    assert (checkout / "workflow" / "main.py").is_file()


@pytest.mark.parametrize("symlink", [False, True])
def test_existing_noncheckout_is_not_replaced(tmp_path, symlink):
    checkout = tmp_path / "checkout"
    if symlink:
        checkout.symlink_to(tmp_path / "missing")
    else:
        checkout.mkdir()

    with pytest.raises(ValueError, match="already exists and is not a checkout"):
        backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))

    if symlink:
        assert checkout.is_symlink()
    else:
        assert checkout.is_dir()


def test_failed_clone_does_not_publish_checkout(tmp_path, monkeypatch):
    def failed_git(*args):
        Path(args[-1]).mkdir()
        return subprocess.CompletedProcess(args, 128, "", "repository not found")

    monkeypatch.setattr(backpack_source, "_git", failed_git)
    checkout = tmp_path / "checkout"
    with pytest.raises(RuntimeError, match="Could not clone.*repository not found"):
        _prepare_new_instance(Namespace(backpack=HUB, clone_to=str(checkout)), "run")

    assert list(tmp_path.iterdir()) == []


def test_invalid_github_backpack_does_not_create_instance(tmp_path, remote_repo):
    _git(remote_repo, "rm", "software/environment.yml")
    _git(remote_repo, "commit", "--quiet", "-m", "Remove environment spec")
    base = tmp_path / "base"
    args = Namespace(backpack=HUB, base_dir=str(base))

    with pytest.raises(ValueError, match="Invalid Floability backpack"):
        _prepare_new_instance(args, "execute")

    assert sorted(path.name for path in base.iterdir()) == ["backpacks"]


@pytest.mark.parametrize(
    "source",
    [
        "https://github.com/owner/repo/tree/main",
        "https://github.com/owner/repo?ref=main",
        "http://github.com/owner/repo",
        "https://github.com.example/owner/repo",
        "git@github.com:owner/repo.git",
        "hub:../repo",
        "https://github.com/owner/..",
    ],
)
def test_unsupported_remote_reference_is_rejected(tmp_path, source):
    base = tmp_path / "base"
    with pytest.raises(ValueError, match="GitHub repository"):
        backpack_source.resolve_backpack_source(source, base_dir=str(base))
    assert not base.exists()


def test_bare_name_remains_local_and_clone_to_requires_github(tmp_path):
    assert backpack_source.resolve_backpack_source("matrix-multiplication") == (
        "matrix-multiplication"
    )
    with pytest.raises(ValueError, match="--clone-to requires"):
        backpack_source.resolve_backpack_source(
            "./matrix-multiplication", clone_to=str(tmp_path / "checkout")
        )
    with pytest.raises(ValueError, match="--clone-to cannot be used with --instance"):
        _is_new_instance_required(Namespace(instance="previous", clone_to="checkout"))
