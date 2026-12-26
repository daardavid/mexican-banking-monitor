"""Unit tests for pure historical percentile calculations (ADR 0019)."""

from __future__ import annotations

import ast
import calendar
import inspect
from datetime import date
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from mx_bank_monitor.config.loader import load_analytics_document
from mx_bank_monitor.config.models import percentile_definition_hash
from mx_bank_monitor.domain.percentiles import (
    HistoricalObservation,
    calculate_historical_percentile,
)


def _month_ends(start_year: int, start_month: int, count: int) -> tuple[date, ...]:
    months: list[date] = []
    year, month = start_year, start_month
    for _ in range(count):
        months.append(date(year, month, calendar.monthrange(year, month)[1]))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return tuple(months)


def _series(
    values: list[str],
    *,
    start: tuple[int, int] = (2025, 3),
    comparabilities: dict[int, str] | None = None,
    versions: dict[int, int] | None = None,
    skip_indices: set[int] | None = None,
) -> tuple[HistoricalObservation, ...]:
    comp_map = comparabilities or {}
    ver_map = versions or {}
    skipped = skip_indices or set()
    months = _month_ends(start[0], start[1], len(values))
    items: list[HistoricalObservation] = []
    for index, (month_end, raw) in enumerate(zip(months, values, strict=True)):
        if index in skipped:
            continue
        items.append(
            HistoricalObservation(
                period_end=month_end,
                metric_value=Decimal(raw),
                comparability=comp_map.get(index, "EXACT"),
                metric_definition_version=ver_map.get(index, 1),
                metric_observation_id=100 + index,
            )
        )
    return tuple(items)


def test_percentiles_module_has_no_pydantic_db_or_dashboard_imports() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "mx_bank_monitor"
        / "domain"
        / "percentiles.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    forbidden = ("pydantic", "psycopg", "streamlit", "plotly", "mx_bank_monitor.dashboard")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith(forbidden)


def test_hand_computed_example_with_ties_and_round_half_even() -> None:
    # 16 observations: 10 below 1.00, 4 equal to 1.00 (including target), 2 above 1.00.
    # Mid-rank = (10 + 4 / 2) / 16 * 100 = 12 / 16 * 100 = 75.0.
    values = [
        "0.50",
        "0.55",
        "0.60",
        "0.65",
        "0.70",
        "0.75",
        "0.80",
        "0.85",
        "0.90",
        "0.95",
        "1.00",
        "1.00",
        "1.00",
        "1.10",
        "1.20",
        "1.00",
    ]
    observations = _series(values, start=(2025, 3))
    result = calculate_historical_percentile(observations, date(2026, 6, 30))

    assert result.percentile == Decimal("75.0")
    assert result.reason is None
    assert result.observations_used == 16
    assert result.window_start == date(2023, 7, 31)
    assert result.window_end == date(2026, 6, 30)
    assert result.missing_months == ()
    assert result.excluded_comparability_months == ()
    assert result.excluded_version_months == ()
    assert result.metric_observation_ids == tuple(range(100, 116))

    # ROUND_HALF_EVEN on exact half-tenths (40 distinct values):
    # lowest -> 1.25 -> 1.2, second lowest -> 3.75 -> 3.8.
    forty = _series([str(i) for i in range(40)], start=(2023, 3))
    lowest = calculate_historical_percentile(
        forty,
        forty[0].period_end,
        window_months=40,
        minimum_observations=1,
    )
    assert lowest.percentile == Decimal("50.0")  # Only 1 observation up to first month.

    forty_lowest_last = _series([*[str(i) for i in range(1, 40)], "0"], start=(2023, 3))
    res_even_down = calculate_historical_percentile(
        forty_lowest_last, date(2026, 6, 30), window_months=40, minimum_observations=13
    )
    assert res_even_down.percentile == Decimal("1.2")

    forty_second_last = _series(["0", *[str(i) for i in range(2, 40)], "1"], start=(2023, 3))
    res_even_up = calculate_historical_percentile(
        forty_second_last, date(2026, 6, 30), window_months=40, minimum_observations=13
    )
    assert res_even_up.percentile == Decimal("3.8")


def test_twelve_observations_rejected_and_thirteen_succeeds() -> None:
    twelve = _series([str(i) for i in range(1, 13)], start=(2025, 7))
    too_short = calculate_historical_percentile(twelve, date(2026, 6, 30))

    assert too_short.percentile is None
    assert too_short.reason == "not_enough_history"
    assert too_short.observations_used == 12
    assert too_short.metric_observation_ids == tuple(range(100, 112))
    assert too_short.missing_months == ()

    thirteen = _series([str(i) for i in range(1, 14)], start=(2025, 6))
    enough = calculate_historical_percentile(thirteen, date(2026, 6, 30))

    # (12 + 0.5) / 13 * 100 = 1250 / 13 = 96.1538... -> 96.2
    assert enough.percentile == Decimal("96.2")
    assert enough.reason is None
    assert enough.observations_used == 13
    assert enough.metric_observation_ids == tuple(range(100, 113))


def test_gap_inside_window_is_explicit() -> None:
    # 14 calendar months from May 2025 to June 2026 with Oct 2025 missing (index 5).
    observations = _series([str(i) for i in range(1, 15)], start=(2025, 5), skip_indices={5})
    result = calculate_historical_percentile(observations, date(2026, 6, 30))

    assert result.percentile == Decimal("96.2")
    assert result.observations_used == 13
    assert result.missing_months == (date(2025, 10, 31),)
    assert 105 not in result.metric_observation_ids


def test_proxy_month_in_window_is_excluded() -> None:
    observations = _series(
        [str(i) for i in range(1, 15)],
        start=(2025, 5),
        comparabilities={3: "PROXY"},
    )
    result = calculate_historical_percentile(observations, date(2026, 6, 30))

    assert result.percentile == Decimal("96.2")
    assert result.observations_used == 13
    assert result.missing_months == ()
    assert result.excluded_comparability_months == (date(2025, 8, 31),)
    assert 103 not in result.metric_observation_ids

    # When excluding PROXY drops usable count from 13 to 12, history is not enough.
    thirteen_with_proxy = _series(
        [str(i) for i in range(1, 14)],
        start=(2025, 6),
        comparabilities={2: "PROXY"},
    )
    blocked = calculate_historical_percentile(thirteen_with_proxy, date(2026, 6, 30))
    assert blocked.percentile is None
    assert blocked.reason == "not_enough_history"
    assert blocked.observations_used == 12
    assert blocked.excluded_comparability_months == (date(2025, 8, 31),)


def test_current_month_proxy_returns_not_comparable() -> None:
    observations = _series(
        [str(i) for i in range(1, 16)],
        start=(2025, 4),
        comparabilities={14: "PROXY"},
    )
    result = calculate_historical_percentile(observations, date(2026, 6, 30))

    assert result.percentile is None
    assert result.reason == "not_comparable"
    assert result.observations_used == 0
    assert result.metric_observation_ids == ()
    assert result.excluded_comparability_months == (date(2026, 6, 30),)


def test_another_metric_definition_version_is_excluded() -> None:
    versions = {0: 1, 1: 1, **{i: 2 for i in range(2, 15)}}
    observations = _series(
        [str(i) for i in range(1, 16)],
        start=(2025, 4),
        versions=versions,
    )
    result = calculate_historical_percentile(observations, date(2026, 6, 30))

    assert result.percentile == Decimal("96.2")
    assert result.observations_used == 13
    assert result.excluded_version_months == (date(2025, 4, 30), date(2025, 5, 31))
    assert result.metric_observation_ids == tuple(range(102, 115))


def test_history_shorter_than_window_and_gap_at_window_start() -> None:
    # 15 consecutive months inside a 36-month window: earlier non-existent months are not gaps.
    short_history = _series([str(i) for i in range(1, 16)], start=(2025, 4))
    short_result = calculate_historical_percentile(short_history, date(2026, 6, 30))
    assert short_result.window_start == date(2023, 7, 31)
    assert short_result.window_end == date(2026, 6, 30)
    assert short_result.observations_used == 15
    assert short_result.missing_months == ()

    # History began in Jan 2023 (before window_start July 2023), and July 2023 is missing.
    long_with_start_gap = _series(
        [str(i) for i in range(42)],
        start=(2023, 1),
        skip_indices={6},  # July 2023
    )
    long_result = calculate_historical_percentile(long_with_start_gap, date(2026, 6, 30))
    assert long_result.window_start == date(2023, 7, 31)
    assert long_result.observations_used == 35
    assert long_result.missing_months == (date(2023, 7, 31),)


def test_order_of_input_does_not_matter() -> None:
    ordered = _series(
        [
            "0.9",
            "1.1",
            "1.0",
            "0.8",
            "1.0",
            "1.2",
            "0.7",
            "1.3",
            "1.0",
            "0.6",
            "1.4",
            "1.0",
            "1.5",
        ],
        start=(2025, 6),
    )
    reversed_input = tuple(reversed(ordered))
    shuffled_input = ordered[::2] + ordered[1::2]

    expected = calculate_historical_percentile(ordered, date(2026, 6, 30))
    assert calculate_historical_percentile(reversed_input, date(2026, 6, 30)) == expected
    assert calculate_historical_percentile(shuffled_input, date(2026, 6, 30)) == expected


def test_missing_target_month_returns_missing_value() -> None:
    observations = _series([str(i) for i in range(1, 15)], start=(2025, 4))
    result = calculate_historical_percentile(observations, date(2026, 6, 30))

    assert result.percentile is None
    assert result.reason == "missing_value"
    assert result.observations_used == 0
    assert result.metric_observation_ids == ()
    assert result.missing_months == (date(2026, 6, 30),)


def test_validation_guards_reject_malformed_inputs() -> None:
    with pytest.raises(ValueError, match="calendar month end"):
        HistoricalObservation(date(2026, 6, 15), Decimal("1"), "EXACT", 1, 1)
    with pytest.raises(ValueError, match="finite Decimal"):
        HistoricalObservation(date(2026, 6, 30), 1.5, "EXACT", 1, 1)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite Decimal"):
        HistoricalObservation(date(2026, 6, 30), Decimal("NaN"), "EXACT", 1, 1)

    obs = HistoricalObservation(date(2026, 6, 30), Decimal("1"), "EXACT", 1, 1)
    with pytest.raises(ValueError, match="duplicate period_end"):
        calculate_historical_percentile((obs, obs), date(2026, 6, 30))
    with pytest.raises(ValueError, match="exclude PROXY"):
        calculate_historical_percentile(
            (obs,), date(2026, 6, 30), allowed_comparabilities={"EXACT", "PROXY"}
        )
    with pytest.raises(ValueError, match="between 1 and window_months"):
        calculate_historical_percentile(
            (obs,), date(2026, 6, 30), window_months=12, minimum_observations=13
        )


def test_a_changed_percentile_needs_a_new_definition_version() -> None:
    document = load_analytics_document(Path("config/analytics.yml"))
    reviewed = {
        (item.code, item.definition_version): percentile_definition_hash(item)
        for item in document.percentiles
    }
    assert reviewed == {
        ("historical_percentile", 1): (
            "ad427f88fa75849a79f66849c730d5c55bfffe6f0baead2d4ba9cef3dc866593"
        )
    }
    source = inspect.getsource(calculate_historical_percentile)
    assert sha256(source.encode()).hexdigest() == (
        "f6c8082ecb9e8c34dd091f1627a2496bb4c6e5f3e910522b4f4af388f0a4f0d9"
    )
