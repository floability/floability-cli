from __future__ import annotations

import os
import shlex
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


def _simulate_terminal(monkeypatch, read_selection):
    monkeypatch.setattr(backpack_source.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(backpack_source.sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", read_selection)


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


def test_url_clones_to_owner_namespace_and_hub_requires_choice(
    tmp_path, remote_repo, monkeypatch
):
    monkeypatch.setattr(backpack_source.sys.stdin, "isatty", lambda: False)
    base = tmp_path / "base"
    checkout = base / "backpacks" / "floability-hub" / "matrix-multiplication"

    resolved = backpack_source.resolve_backpack_source(
        URL.removesuffix(".git") + "/", base_dir=str(base)
    )
    assert resolved == str(checkout)
    main = checkout / "workflow" / "main.py"
    assert main.read_text() == "print('hello')\n"
    assert backpack_source.resolve_backpack_source(HUB, base_dir=str(base)) == resolved

    main.write_text("print('local edit')\n")
    (remote_repo / "new-file").touch()
    _git(remote_repo, "add", "new-file")
    _git(remote_repo, "commit", "--quiet", "-m", "Update upstream")

    args = Namespace(backpack=HUB, base_dir=str(base))
    with pytest.raises(ValueError, match="has local changes") as error:
        _prepare_new_instance(args, "execute")
    assert f"floability execute --backpack {checkout} --base-dir {base}" in str(
        error.value
    )
    assert (
        f"floability execute --backpack {URL} --base-dir {base} --force-checkout"
        in str(error.value)
    )
    assert list(base.iterdir()) == [base / "backpacks"]

    args = Namespace(
        backpack=str(checkout), base_dir=str(base), manager_name="test-manager"
    )
    ctx = _prepare_new_instance(args, "execute")
    try:
        assert ctx.entrypoint_path.read_text() == "print('local edit')\n"
    finally:
        release_instance_lock(ctx.root)
    assert main.read_text() == "print('local edit')\n"
    assert not (checkout / "new-file").exists()


@pytest.mark.parametrize("change", ["untracked", "staged", "commit"])
def test_local_changes_are_rejected_without_an_explicit_choice(
    tmp_path, remote_repo, monkeypatch, change
):
    monkeypatch.setattr(backpack_source.sys.stdin, "isatty", lambda: False)
    checkout = tmp_path / "checkout"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    (checkout / "added-file").touch()
    if change != "untracked":
        _git(checkout, "add", "added-file")
    if change == "commit":
        _git(checkout, "config", "user.name", "Floability Test")
        _git(checkout, "config", "user.email", "floability-test@example.com")
        _git(checkout, "commit", "--quiet", "-m", "Local commit")

    with pytest.raises(ValueError, match="has local changes"):
        backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))


@pytest.mark.parametrize("force_checkout", [False, True])
def test_replacing_checkout_picks_upstream_and_backs_up_local_edits(
    tmp_path, remote_repo, monkeypatch, capsys, force_checkout
):
    checkout = tmp_path / "checkout"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    main_path = Path("workflow/main.py")
    (checkout / main_path).write_text("print('local edit')\n")
    (checkout / "local-notes").write_text("not committed\n")
    (remote_repo / main_path).write_text("print('upstream update')\n")
    _git(remote_repo, "commit", "--quiet", "-am", "Update upstream")

    def select_replacement(_prompt):
        if force_checkout:
            pytest.fail("--force-checkout should not prompt")
        return "2"

    _simulate_terminal(monkeypatch, select_replacement)
    assert backpack_source.resolve_backpack_source(
        HUB, clone_to=str(checkout), force_checkout=force_checkout
    ) == str(checkout)
    assert (checkout / main_path).read_text() == "print('upstream update')\n"
    assert not (checkout / "local-notes").exists()
    [backup] = tmp_path.glob(".floability-backup-*/checkout")
    assert (backup / main_path).read_text() == "print('local edit')\n"
    assert (backup / "local-notes").read_text() == "not committed\n"
    output = capsys.readouterr().out
    assert str(backup) in output
    assert ("3. Cancel [default]" in output) is not force_checkout
    assert backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout)) == str(
        checkout
    )


def test_prompt_can_run_modified_checkout_without_replacing_it(
    tmp_path, remote_repo, monkeypatch, capsys
):
    base = tmp_path / "base"
    checkout = Path(backpack_source.resolve_backpack_source(HUB, base_dir=str(base)))
    main = checkout / "workflow" / "main.py"
    main.write_text("print('local edit')\n")

    answers = iter(["invalid", "1"])
    _simulate_terminal(monkeypatch, lambda _prompt: next(answers))
    args = Namespace(backpack=HUB, base_dir=str(base), manager_name="test-manager")
    ctx = _prepare_new_instance(args, "execute")
    try:
        assert ctx.entrypoint_path.read_text() == "print('local edit')\n"
    finally:
        release_instance_lock(ctx.root)

    assert main.read_text() == "print('local edit')\n"
    assert not list(checkout.parent.glob(".floability-backup-*"))
    output = capsys.readouterr().out
    assert f"A checkout of {HUB} already exists at:\n  {checkout}" in output
    assert "last known GitHub revision" in output
    assert "Choose 1, 2, or 3." in output


@pytest.mark.parametrize("selection", ["3", "", None])
def test_cancel_keeps_checkout_without_creating_instance(
    tmp_path, remote_repo, monkeypatch, capsys, selection
):
    base = tmp_path / "base"
    checkout = Path(backpack_source.resolve_backpack_source(HUB, base_dir=str(base)))
    local_file = checkout / "local-notes"
    local_file.write_text("keep these notes\n")

    def cancel(_prompt):
        if selection is None:
            raise EOFError
        return selection

    _simulate_terminal(monkeypatch, cancel)
    with pytest.raises(ValueError, match="checkout canceled"):
        _prepare_new_instance(Namespace(backpack=HUB, base_dir=str(base)), "run")

    assert local_file.read_text() == "keep these notes\n"
    assert list(base.iterdir()) == [base / "backpacks"]
    assert not list(checkout.parent.glob(".floability-backup-*"))
    assert "3. Cancel [default]" in capsys.readouterr().out


def test_failed_force_clone_preserves_checkout(tmp_path, remote_repo, monkeypatch):
    checkout = tmp_path / "checkout"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    main = checkout / "workflow" / "main.py"
    main.write_text("print('local edit')\n")

    real_git = backpack_source._git

    def fail_clone(*args):
        if args[0] == "clone":
            return subprocess.CompletedProcess(args, 128, "", "server unavailable")
        return real_git(*args)

    monkeypatch.setattr(backpack_source, "_git", fail_clone)
    with pytest.raises(RuntimeError, match="Could not clone.*server unavailable"):
        backpack_source.resolve_backpack_source(
            HUB, clone_to=str(checkout), force_checkout=True
        )

    assert main.read_text() == "print('local edit')\n"
    assert not list(tmp_path.glob(".floability-backup-*"))


def test_failed_force_publish_restores_checkout(tmp_path, remote_repo, monkeypatch):
    checkout = tmp_path / "checkout"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    main = checkout / "workflow" / "main.py"
    main.write_text("print('local edit')\n")

    def fail_publish(*args):
        raise OSError("cannot publish checkout")

    monkeypatch.setattr(backpack_source, "_publish_checkout", fail_publish)
    with pytest.raises(RuntimeError, match="Could not publish the new checkout"):
        backpack_source.resolve_backpack_source(
            HUB, clone_to=str(checkout), force_checkout=True
        )

    assert main.read_text() == "print('local edit')\n"
    assert not list(tmp_path.glob(".floability-backup-*"))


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


@pytest.mark.parametrize("redirected_stream", ["stdin", "stdout"])
def test_checkout_error_quotes_custom_path_and_preserves_mode(
    tmp_path, remote_repo, monkeypatch, capsys, redirected_stream
):
    checkout = tmp_path / "a custom checkout"
    base = tmp_path / "a custom base"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    (checkout / "untracked").touch()

    _simulate_terminal(monkeypatch, lambda _prompt: pytest.fail("Should not prompt"))
    stream = getattr(backpack_source.sys, redirected_stream)
    monkeypatch.setattr(stream, "isatty", lambda: False)
    args = Namespace(backpack=HUB, clone_to=str(checkout), base_dir=str(base))
    with pytest.raises(ValueError, match="has local changes") as error:
        _prepare_new_instance(args, "run")

    commands = [
        shlex.split(line.strip())
        for line in str(error.value).splitlines()
        if line.startswith("  floability ")
    ]
    assert commands == [
        ["floability", "run", "--backpack", str(checkout), "--base-dir", str(base)],
        [
            "floability",
            "run",
            "--backpack",
            URL,
            "--base-dir",
            str(base),
            "--force-checkout",
            "--clone-to",
            str(checkout),
        ],
    ]
    assert not base.exists()
    assert "3. Cancel" not in capsys.readouterr().out


@pytest.mark.parametrize("force_checkout", [False, True])
def test_existing_checkout_with_wrong_origin_is_not_changed(
    tmp_path, remote_repo, monkeypatch, capsys, force_checkout
):
    checkout = tmp_path / "checkout"
    backpack_source.resolve_backpack_source(HUB, clone_to=str(checkout))
    _git(
        checkout,
        "remote",
        "set-url",
        "origin",
        "https://github.com/elsewhere/matrix.git",
    )

    _simulate_terminal(monkeypatch, lambda _prompt: pytest.fail("Should not prompt"))
    with pytest.raises(ValueError, match="already exists and is not a checkout"):
        backpack_source.resolve_backpack_source(
            HUB, clone_to=str(checkout), force_checkout=force_checkout
        )

    assert (checkout / "workflow" / "main.py").is_file()
    assert "3. Cancel" not in capsys.readouterr().out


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


def test_destination_that_appears_while_cloning_is_left_untouched(
    tmp_path, remote_repo, monkeypatch
):
    destination = tmp_path / "checkout"
    real_git = backpack_source._git

    def git_with_concurrent_creation(*args):
        result = real_git(*args)
        if args[0] == "clone":
            destination.mkdir()
            (destination / "unrelated-file").write_text("do not overwrite\n")
        return result

    monkeypatch.setattr(backpack_source, "_git", git_with_concurrent_creation)
    with pytest.raises(RuntimeError, match="destination appeared while cloning"):
        backpack_source.resolve_backpack_source(HUB, clone_to=str(destination))

    assert sorted(path.name for path in destination.iterdir()) == ["unrelated-file"]
    assert not list(tmp_path.glob(".floability-clone-*"))
    assert not list(tmp_path.glob(".floability-backup-*"))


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
    with pytest.raises(ValueError, match="only supported with a GitHub URL"):
        backpack_source.resolve_backpack_source(
            "./matrix-multiplication", clone_to=str(tmp_path / "checkout")
        )
    with pytest.raises(ValueError, match="--clone-to cannot be used with --instance"):
        _is_new_instance_required(Namespace(instance="previous", clone_to="checkout"))


def test_force_checkout_requires_a_github_backpack():
    with pytest.raises(ValueError, match="only supported with a GitHub URL"):
        backpack_source.resolve_backpack_source(
            "./matrix-multiplication", force_checkout=True
        )
    with pytest.raises(
        ValueError, match="--force-checkout cannot be used with --instance"
    ):
        _is_new_instance_required(Namespace(instance="previous", force_checkout=True))
