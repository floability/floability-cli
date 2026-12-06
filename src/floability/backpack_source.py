"""Resolve GitHub backpack references to local Git checkouts."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory, mkdtemp

from .utils import normalize_cli_base_dir
from .output import current_output

_GITHUB_URL = re.compile(
    r"https://github\.com/([a-z0-9][a-z0-9-]*)/([a-z0-9_.-]+)/?",
    re.IGNORECASE | re.ASCII,
)
_REPO_NAME = re.compile(r"[a-zA-Z0-9_.-]+")


def resolve_backpack_source(
    source: str | None,
    *,
    base_dir: str | None = None,
    clone_to: str | None = None,
    force_checkout: bool = False,
    mode: str = "run",
) -> str | None:
    """Return a local path, cloning a supported GitHub reference if needed."""
    repository = _github_repository(source) if source else None

    if repository is None:
        if clone_to is not None or force_checkout:
            raise ValueError(
                "--clone-to and --force-checkout are only supported with "
                "a GitHub URL or hub:NAME in --backpack."
            )

        return source

    owner, name = repository
    url = f"https://github.com/{owner}/{name}.git"
    if clone_to is not None:
        if not clone_to.strip():
            raise ValueError("--clone-to requires a nonempty checkout path.")
        destination = Path(clone_to).expanduser().absolute()
    else:
        destination = normalize_cli_base_dir(base_dir) / "backpacks" / owner / name

    try:
        if _ensure_checkout(destination, url, force_checkout=force_checkout):
            if _has_local_changes(destination):
                raise ValueError(
                    _checkout_choices(destination, url, mode, base_dir, clone_to)
                )
            current_output().emit(f"[floability] Reusing backpack checkout: {destination}")
    except OSError as error:
        raise RuntimeError(
            f"Could not prepare backpack at {destination}: {error}"
        ) from error
    return str(destination)


def _github_repository(source: str) -> tuple[str, str] | None:
    """Recognize repository-root URLs and explicit Floability Hub shorthand."""
    if source.startswith("hub:"):
        owner = "floability-hub"
        name = source.removeprefix("hub:")
    elif "://" in source or source.startswith("git@github.com:"):
        match = _GITHUB_URL.fullmatch(source)
        if match is None:
            raise ValueError(
                "Use an HTTPS GitHub repository URL such as "
                "https://github.com/OWNER/REPO (not a branch or file URL)."
            )
        owner, name = match.groups()
    else:
        return None

    name = name.removesuffix(".git")
    if name in {"", ".", ".."} or _REPO_NAME.fullmatch(name) is None:
        raise ValueError(
            "Invalid GitHub repository name; use hub:NAME or a repository URL."
        )
    return owner, name


def _ensure_checkout(destination: Path, url: str, *, force_checkout: bool) -> bool:
    """Prepare a checkout; return True if reusing an existing copy."""
    exists = destination.exists() or destination.is_symlink()
    if exists:
        _require_matching_origin(destination, url)
        if not force_checkout:
            return True

        git_dir = destination / ".git"
        if (
            not git_dir.is_dir()
            or git_dir.is_symlink()
            or (git_dir / "worktrees").is_dir()
        ):
            raise ValueError(
                f"Cannot replace a linked Git checkout: {destination}. "
                "Use --clone-to PATH to choose a new location."
            )
        original_stat = destination.stat()

    destination.parent.mkdir(parents=True, exist_ok=True)
    current_output().emit(f"[floability] Cloning backpack {url} to {destination}")

    with TemporaryDirectory(
        prefix=".floability-clone-", dir=destination.parent
    ) as temp:
        checkout = Path(temp) / "checkout"
        result = _git("clone", "--depth", "1", "--", url, str(checkout))
        if result.returncode != 0:
            detail = (
                result.stderr.strip() or f"Git exited with status {result.returncode}"
            )
            raise RuntimeError(f"Could not clone backpack {url}: {detail}")

        if exists:
            _require_matching_origin(destination, url)
            if not os.path.samestat(original_stat, destination.stat()):
                raise RuntimeError(
                    f"Checkout changed while cloning: {destination}. Retry."
                )
            _replace_checkout(checkout, destination)
            return False

        try:
            _publish_checkout(checkout, destination)
        except FileExistsError:
            _require_matching_origin(destination, url)
            return True

    return False


def _require_matching_origin(destination: Path, url: str) -> None:
    if not destination.is_symlink() and (destination / ".git").exists():
        origin = _git(
            "-C", str(destination), "config", "--local", "--get", "remote.origin.url"
        )
        if origin.returncode == 0:
            expected = url.removesuffix(".git").casefold()
            actual = origin.stdout.strip().rstrip("/").removesuffix(".git").casefold()
            if actual == expected:
                return

    raise ValueError(
        f"Checkout destination already exists and is not a checkout of {url}: "
        f"{destination}. Use --clone-to PATH to choose another location."
    )


def _checkout_choices(
    destination: Path,
    url: str,
    mode: str,
    base_dir: str | None,
    clone_to: str | None,
) -> str:
    base_args = ["--base-dir", base_dir] if base_dir else []
    local_command = ["floability", mode, "--backpack", str(destination), *base_args]
    force_command = [
        "floability",
        mode,
        "--backpack",
        url,
        *base_args,
        "--force-checkout",
    ]
    if clone_to is not None:
        force_command.extend(["--clone-to", str(destination)])

    return (
        f"GitHub backpack checkout has local changes or does not match its "
        f"recorded GitHub revision: {destination}.\n"
        f"To run the local version:\n  {shlex.join(local_command)}\n"
        f"To replace it from GitHub (the old checkout is backed up):\n"
        f"  {shlex.join(force_command)}\n"
        "Add any other options from your original command as needed."
    )


def _has_local_changes(destination: Path) -> bool:
    status = _git(
        "-C", str(destination), "status", "--porcelain=v1", "--untracked-files=normal"
    )
    if status.returncode != 0:
        raise RuntimeError(
            f"Could not check Git status at {destination}: {status.stderr.strip()}"
        )
    if status.stdout:
        return True

    # This compares against information already in the clone; no fetch is needed.
    revisions = _git(
        "-C", str(destination), "rev-parse", "HEAD", "refs/remotes/origin/HEAD"
    )
    if revisions.returncode != 0:
        return True  # No recorded remote default to compare with.

    local, upstream = revisions.stdout.splitlines()
    return local != upstream


def _publish_checkout(checkout: Path, destination: Path) -> None:
    # Reserve the final path so rename cannot replace someone else's directory.
    destination.mkdir()
    try:
        checkout.rename(destination)
    except OSError:
        with suppress(OSError):
            destination.rmdir()
        raise


def _replace_checkout(checkout: Path, destination: Path) -> None:
    # Put the old checkout outside the clone's temporary directory so cleanup
    # cannot delete it, even if publishing the new checkout fails.
    backup_dir = Path(mkdtemp(prefix=".floability-backup-", dir=destination.parent))
    backup = backup_dir / destination.name
    try:
        destination.rename(backup)
    except OSError:
        with suppress(OSError):
            backup_dir.rmdir()
        raise

    current_output().emit(f"[floability] Previous backpack checkout saved at: {backup}")
    try:
        _publish_checkout(checkout, destination)
    except OSError as error:
        if not destination.exists() and not destination.is_symlink():
            with suppress(OSError):
                backup.rename(destination)
                backup_dir.rmdir()

        raise RuntimeError(
            f"Could not publish the new checkout at {destination}. "
            f"The previous checkout is at {backup if backup.exists() else destination}."
        ) from error


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            ["git", *args],
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError as error:
        raise RuntimeError(
            "Git is required for GitHub backpacks. Install git and retry."
        ) from error
