"""Git provenance of the reviewed code and configuration that a command runs."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

_GIT_SHA = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")
_REVIEWED_PATHS = (":(glob)config/*.yml", ":(glob)src/**/*.py")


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


def resolve_git_sha(repository_root: Path) -> str:
    """Return the HEAD commit, only when reviewed YAML and package code match it."""
    if _git(repository_root, "status", "--porcelain", "--", *_REVIEWED_PATHS).strip():
        raise ProvenanceError("configuration or package code has uncommitted changes")
    sha = _git(repository_root, "rev-parse", "HEAD").strip()
    if _GIT_SHA.fullmatch(sha) is None:
        raise ProvenanceError("the Git commit of this checkout is not a full SHA")
    return sha
