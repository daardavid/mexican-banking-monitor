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


def _resolve(config_dir: Path) -> str:
    return resolve_git_sha(config_dir, package_dir=config_dir.parent.resolve() / "src" / "package")


def test_code_from_another_checkout_is_rejected(repository: Path) -> None:
    with pytest.raises(ProvenanceError, match="does not come from this checkout"):
        resolve_git_sha(repository / "config")


def test_clean_checkout_returns_head(repository: Path) -> None:
    assert _resolve(repository / "config") == _git(repository, "rev-parse", "HEAD")


def test_unrelated_changes_do_not_block(repository: Path) -> None:
    (repository / "notes.md").write_text("draft", encoding="utf-8")
    (repository / "config" / "CLAUDE.md").write_text("draft", encoding="utf-8")

    assert _resolve(repository / "config") == _git(repository, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    "path", ["config/sources.yml", "config/new.yml", "src/package/module.py", "src/package/new.py"]
)
def test_reviewed_files_must_match_the_commit(repository: Path, path: str) -> None:
    (repository / path).write_text("changed: 1\n", encoding="utf-8")

    with pytest.raises(ProvenanceError, match="uncommitted changes"):
        _resolve(repository / "config")


def test_a_folder_without_git_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(ProvenanceError, match="could not be read"):
        resolve_git_sha(tmp_path / "missing")


@pytest.mark.parametrize("folder", ["other", "nested/config"])
def test_only_the_reviewed_config_folder_is_accepted(repository: Path, folder: str) -> None:
    (repository / folder).mkdir(parents=True)

    with pytest.raises(ProvenanceError, match="only the config folder"):
        _resolve(repository / folder)
