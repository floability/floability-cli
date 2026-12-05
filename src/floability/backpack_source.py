"""Resolve GitHub backpack references to local Git checkouts."""

from __future__ import annotations

import os
import re
import subprocess
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from .utils import normalize_cli_base_dir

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
) -> str | None:
    """Return a local path, cloning a supported GitHub reference if needed."""
    repository = _github_repository(source) if source else None
    if repository is None:
        if clone_to is not None:
            raise ValueError(
                "--clone-to requires a GitHub URL or hub:NAME in --backpack."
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
        _ensure_checkout(destination, url)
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


def _ensure_checkout(destination: Path, url: str) -> None:
    if destination.exists() or destination.is_symlink():
        _reuse_checkout(destination, url)
        return

    destination.parent.mkdir(parents=True, exist_ok=True)
    print(f"[floability] Cloning backpack {url} to {destination}")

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

        # Reserve the final path so rename cannot replace someone else's directory.
        try:
            destination.mkdir()
        except FileExistsError:
            _reuse_checkout(destination, url)
            return

        try:
            checkout.rename(destination)
        except OSError:
            with suppress(OSError):
                destination.rmdir()
            raise


def _reuse_checkout(destination: Path, url: str) -> None:
    if not destination.is_symlink() and (destination / ".git").exists():
        origin = _git(
            "-C", str(destination), "config", "--local", "--get", "remote.origin.url"
        )
        if origin.returncode == 0:
            expected = url.removesuffix(".git").casefold()
            actual = origin.stdout.strip().rstrip("/").removesuffix(".git").casefold()
            if actual == expected:
                print(f"[floability] Reusing backpack checkout: {destination}")
                return

    raise ValueError(
        f"Checkout destination already exists and is not a checkout of {url}: "
        f"{destination}. Use --clone-to PATH to choose another location."
    )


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
