"""Git provenance of the reviewed code and configuration that a command runs."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

_PACKAGE_DIR = Path(__file__).resolve().parent
_GIT_SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_REVIEWED_PATHS = (":(glob)config/*.yml", ":(glob)src/**/*.py", ":(glob)src/**/*.pem")


class ProvenanceError(RuntimeError):
    """The running code or configuration cannot be tied to one commit."""


def _git(root: Path, *arguments: str) -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *arguments],
            check=True,
            capture_output=True,
            encoding="utf-8",
        ).stdout
    except (OSError, subprocess.CalledProcessError, UnicodeError):
        raise ProvenanceError("the Git commit of this checkout could not be read") from None


def resolve_git_sha(config_dir: Path, *, package_dir: Path = _PACKAGE_DIR) -> str:
    """Return the HEAD commit, only when reviewed YAML and package code match it.

    ``config_dir`` must be the ``config`` folder at the top of the checkout, and the running
    package must come from that checkout: the check covers nothing else.
    """
    repository_root = Path(_git(config_dir, "rev-parse", "--show-toplevel").strip())
    if config_dir.resolve() != (repository_root / "config").resolve():
        raise ProvenanceError("only the config folder of this checkout is reviewed")
    if package_dir.parent != (repository_root / "src").resolve():
        raise ProvenanceError("the running package does not come from this checkout")
    if _git(repository_root, "status", "--porcelain", "--", *_REVIEWED_PATHS).strip():
        raise ProvenanceError("configuration or package code has uncommitted changes")
    sha = _git(repository_root, "rev-parse", "HEAD").strip()
    if _GIT_SHA.fullmatch(sha) is None:
        raise ProvenanceError("the Git commit of this checkout is not a full SHA")
    return sha
