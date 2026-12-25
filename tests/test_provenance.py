from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from mx_bank_monitor.provenance import ProvenanceError, resolve_git_sha


def _git(root: Path, *arguments: str) -> str:
    identity = ("-c", "user.name=test", "-c", "user.email=test@example.invalid")
    return subprocess.run(
        ["git", "-C", str(root), *identity, *arguments],
        check=True,
        capture_output=True,
        encoding="utf-8",
    ).stdout.strip()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    (tmp_path / "config").mkdir()
    (tmp_path / "src" / "package").mkdir(parents=True)
    (tmp_path / "config" / "sources.yml").write_text("a: 1\n", encoding="utf-8")
    (tmp_path / "src" / "package" / "module.py").write_text("A = 1\n", encoding="utf-8")
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "--quiet", "-m", "initial")
    return tmp_path


def test_clean_checkout_returns_head(repository: Path) -> None:
    assert resolve_git_sha(repository) == _git(repository, "rev-parse", "HEAD")


def test_unrelated_changes_do_not_block(repository: Path) -> None:
    (repository / "notes.md").write_text("draft", encoding="utf-8")
    (repository / "config" / "CLAUDE.md").write_text("draft", encoding="utf-8")

    assert resolve_git_sha(repository) == _git(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "path", ["config/sources.yml", "config/new.yml", "src/package/module.py", "src/package/new.py"]
)
def test_reviewed_files_must_match_the_commit(repository: Path, path: str) -> None:
    (repository / path).write_text("changed: 1\n", encoding="utf-8")

    with pytest.raises(ProvenanceError, match="uncommitted changes"):
        resolve_git_sha(repository)


def test_a_folder_without_git_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ProvenanceError, match="could not be read"):
        resolve_git_sha(tmp_path / "missing")
