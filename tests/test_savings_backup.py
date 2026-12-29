from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml

from mx_bank_monitor.domain.savings_backup import (
    LAPTOP_MARKER,
    decide_backup,
    parse_commits,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2027, 1, 20, 18, tzinfo=UTC)
LAPTOP = f"Publish tasas.json {LAPTOP_MARKER}"
BACKUP = "Publish tasas.json"


def _day(day: int) -> datetime:
    return datetime(2027, 1, day, 18, tzinfo=UTC)


@pytest.mark.parametrize(
    ("commits", "manual", "run", "notice"),
    [
        ([], False, True, "none"),
        ([(BACKUP, _day(19))], False, True, "none"),
        ([(LAPTOP, _day(20))], False, False, "close"),
        ([(LAPTOP, _day(15))], False, False, "close"),
        ([(LAPTOP, _day(14))], False, True, "open"),
        # A backup publication does not make the laptop look alive.
        ([(BACKUP, _day(19)), (LAPTOP, _day(10))], False, True, "open"),
        # A manual run by mistake does not restart the daily backup.
        ([(BACKUP, _day(19)), (LAPTOP, _day(18))], False, False, "close"),
        ([(LAPTOP, _day(19))], True, True, "close"),
    ],
)
def test_backup_runs_only_when_the_laptop_is_stale(
    commits: list[tuple[str, datetime]], manual: bool, run: bool, notice: str
) -> None:
    decision = decide_backup(commits, now=NOW, manual=manual)
    assert (decision.run, decision.notice) == (run, notice)


def test_parse_commits_reads_the_api_shape_and_rejects_others() -> None:
    payload = [{"commit": {"message": LAPTOP, "committer": {"date": "2027-01-19T18:00:00Z"}}}]
    assert parse_commits(payload) == [(LAPTOP, _day(19))]
    with pytest.raises(ValueError, match="commit"):
        parse_commits([{"commit": {}}])


def test_workflow_gates_reading_and_laptop_runner_uses_its_own_clone() -> None:
    text = (ROOT / ".github" / "workflows" / "read-savings-rates.yml").read_text(encoding="utf-8")
    jobs = yaml.safe_load(text)["jobs"]
    assert jobs["read"]["needs"] == "gate"
    assert jobs["read"]["if"] == "${{ needs.gate.outputs.run == 'true' }}"
    assert jobs["gate"]["permissions"] == {"contents": "read", "issues": "write"}
    runner = (ROOT / "scripts" / "local_savings_rates.sh").read_text(encoding="utf-8")
    assert ".mbm-runner" in runner
    assert "PUBLIC_DATA_PUBLISHER=laptop" in runner
    publish = (ROOT / "scripts" / "publish_public_data.sh").read_text(encoding="utf-8")
    assert LAPTOP_MARKER in publish
