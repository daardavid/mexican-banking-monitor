"""Pure historical percentile calculation over published monthly values (ADR 0019)."""

from __future__ import annotations

import calendar
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from mx_bank_monitor.domain.metric_engine import round_half_even

type PercentileUnavailableReason = Literal[
    "missing_value",
    "not_comparable",
    "not_enough_history",
]

_FORBIDDEN_COMPARABILITIES = frozenset({"PROXY", "NOT_COMPARABLE"})


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _is_month_end(value: date) -> bool:
    return value.day == calendar.monthrange(value.year, value.month)[1]


def _window_start(target_period: date, window_months: int) -> date:
    total_months = target_period.year * 12 + (target_period.month - 1)
    start_year, start_month_zero = divmod(total_months - (window_months - 1), 12)
    return _month_end(start_year, start_month_zero + 1)


def _iter_month_ends(first_month: date, last_month: date) -> tuple[date, ...]:
    months: list[date] = []
    year, month = first_month.year, first_month.month
    while (year, month) <= (last_month.year, last_month.month):
        months.append(_month_end(year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return tuple(months)


@dataclass(frozen=True, slots=True)
class HistoricalObservation:
    """One published monthly value of a single bank and metric."""

    period_end: date
    metric_value: Decimal
    comparability: str
    metric_definition_version: int
    metric_observation_id: int

    def __post_init__(self) -> None:
        period: object = self.period_end
        if type(period) is not date or not _is_month_end(self.period_end):
            raise ValueError("period_end must be a calendar month end")
        value: object = self.metric_value
        if type(value) is not Decimal or not self.metric_value.is_finite():
            raise ValueError("metric_value must be a finite Decimal")
        version: object = self.metric_definition_version
        if type(version) is not int or self.metric_definition_version < 1:
            raise ValueError("metric_definition_version must be a positive integer")
        obs_id: object = self.metric_observation_id
        if type(obs_id) is not int or self.metric_observation_id < 1:
            raise ValueError("metric_observation_id must be a positive integer")


@dataclass(frozen=True, slots=True)
class HistoricalPercentileResult:
    """Historical mid-rank percentile and explicit window coverage for one bank and month."""

    percentile: Decimal | None
    reason: PercentileUnavailableReason | None
    observations_used: int
    window_start: date
    window_end: date
    missing_months: tuple[date, ...]
    excluded_comparability_months: tuple[date, ...]
    excluded_version_months: tuple[date, ...]
    metric_observation_ids: tuple[int, ...]


def calculate_historical_percentile(
    observations: Sequence[HistoricalObservation],
    target_period: date,
    *,
    window_months: int = 36,
    minimum_observations: int = 13,
    allowed_comparabilities: Collection[str] = frozenset({"EXACT"}),
) -> HistoricalPercentileResult:
    """Place one bank's month within its own trailing calendar-month window.

    Uses mid-rank ``(below + equal / 2) / n * 100`` rounded once with ``ROUND_HALF_EVEN`` to
    one decimal place. Input order does not affect the result.
    """
    period_arg: object = target_period
    if type(period_arg) is not date or not _is_month_end(target_period):
        raise ValueError("target_period must be a calendar month end")
    if type(window_months) is not int or window_months < 1:
        raise ValueError("window_months must be a positive integer")
    if (
        type(minimum_observations) is not int
        or minimum_observations < 1
        or minimum_observations > window_months
    ):
        raise ValueError("minimum_observations must be between 1 and window_months")
    allowed = frozenset(allowed_comparabilities)
    if not allowed or (allowed & _FORBIDDEN_COMPARABILITIES):
        raise ValueError("allowed_comparabilities must be non-empty and exclude PROXY")

    by_period: dict[date, HistoricalObservation] = {}
    for item in observations:
        if item.period_end in by_period:
            raise ValueError(f"duplicate period_end: {item.period_end.isoformat()}")
        by_period[item.period_end] = item

    window_end = target_period
    window_start = _window_start(target_period, window_months)

    history_dates = [period for period in by_period if period <= window_end]
    if history_dates:
        effective_start = max(min(history_dates), window_start)
        missing_months = tuple(
            month
            for month in _iter_month_ends(effective_start, window_end)
            if month not in by_period
        )
    else:
        missing_months = ()

    in_window = tuple(
        by_period[period]
        for period in sorted(by_period)
        if window_start <= period <= window_end
    )
    excluded_comparability = tuple(
        item.period_end for item in in_window if item.comparability not in allowed
    )

    target = by_period.get(window_end)
    if target is None:
        return HistoricalPercentileResult(
            percentile=None,
            reason="missing_value",
            observations_used=0,
            window_start=window_start,
            window_end=window_end,
            missing_months=missing_months,
            excluded_comparability_months=excluded_comparability,
            excluded_version_months=(),
            metric_observation_ids=(),
        )

    excluded_version = tuple(
        item.period_end
        for item in in_window
        if item.metric_definition_version != target.metric_definition_version
    )
    if target.comparability not in allowed:
        return HistoricalPercentileResult(
            percentile=None,
            reason="not_comparable",
            observations_used=0,
            window_start=window_start,
            window_end=window_end,
            missing_months=missing_months,
            excluded_comparability_months=excluded_comparability,
            excluded_version_months=excluded_version,
            metric_observation_ids=(),
        )

    usable = tuple(
        item
        for item in in_window
        if item.comparability in allowed
        and item.metric_definition_version == target.metric_definition_version
    )
    used_ids = tuple(item.metric_observation_id for item in usable)
    if len(usable) < minimum_observations:
        return HistoricalPercentileResult(
            percentile=None,
            reason="not_enough_history",
            observations_used=len(usable),
            window_start=window_start,
            window_end=window_end,
            missing_months=missing_months,
            excluded_comparability_months=excluded_comparability,
            excluded_version_months=excluded_version,
            metric_observation_ids=used_ids,
        )

    below = sum(1 for item in usable if item.metric_value < target.metric_value)
    equal = sum(1 for item in usable if item.metric_value == target.metric_value)
    exact = Fraction(2 * below + equal, 2 * len(usable)) * 100
    return HistoricalPercentileResult(
        percentile=round_half_even(exact, 1),
        reason=None,
        observations_used=len(usable),
        window_start=window_start,
        window_end=window_end,
        missing_months=missing_months,
        excluded_comparability_months=excluded_comparability,
        excluded_version_months=excluded_version,
        metric_observation_ids=used_ids,
    )
