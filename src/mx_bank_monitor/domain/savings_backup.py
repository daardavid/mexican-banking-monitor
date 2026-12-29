"""Decide whether GitHub must read savings rates as a backup for the laptop.

The laptop is the main publisher and marks its commits in the ``datos`` branch.
The age is measured from the laptop's last commit, not from ``generado``,
because a backup publication also moves ``generado``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

LAPTOP_MARKER = "(laptop)"
MAX_LAPTOP_AGE_DAYS = 5
_MEXICO_CITY = ZoneInfo("America/Mexico_City")


@dataclass(frozen=True)
class BackupDecision:
    run: bool
    notice: str
    """``open``, ``close``, or ``none`` for the stale-laptop issue."""


def decide_backup(
    commits: Sequence[tuple[str, datetime]], *, now: datetime, manual: bool
) -> BackupDecision:
    """``commits`` are (message, committed at) for ``tasas.json``, newest first."""
    laptop = next((when for message, when in commits if LAPTOP_MARKER in message), None)
    if laptop is None:
        return BackupDecision(run=True, notice="none")
    age = now.astimezone(_MEXICO_CITY).date() - laptop.astimezone(_MEXICO_CITY).date()
    stale = age.days > MAX_LAPTOP_AGE_DAYS
    return BackupDecision(run=stale or manual, notice="open" if stale else "close")


def parse_commits(payload: object) -> list[tuple[str, datetime]]:
    """Parse the GitHub ``repos/{repo}/commits`` response."""
    if not isinstance(payload, list):
        raise ValueError("commits must be a list")
    commits: list[tuple[str, datetime]] = []
    for item in payload:
        try:
            message = item["commit"]["message"]
            when = datetime.fromisoformat(item["commit"]["committer"]["date"])
        except (KeyError, TypeError, ValueError) as error:
            raise ValueError("unexpected commit entry") from error
        if not isinstance(message, str) or when.tzinfo is None:
            raise ValueError("unexpected commit entry")
        commits.append((message, when))
    return commits
