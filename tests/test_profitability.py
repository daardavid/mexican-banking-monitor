"""Unit, configuration, and database tests for return on assets (ROA) and on equity (ROE)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

import pytest
from test_metric_engine import _backfill_periods, _calculate, _metric_by_code
from test_regulatory_slice import CONFIG_DIR, _rows

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.dashboard.data import (
    display_concept_label,
    display_metric_label,
    format_alert_metric_phrase_es,
)
from mx_bank_monitor.domain.metric_engine import METRIC_IMPLEMENTATIONS, MetricUndefinedError
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore

_RETURN = METRIC_IMPLEMENTATIONS["return_on_average_balance"]
# The thirteen months that end in June 2026.
_MONTHS = tuple(f"{2025 + (month - 1) // 12}{(month - 1) % 12 + 1:02d}" for month in range(6, 19))


def _inputs(monthly_income: list[str], last_month: int, balances: list[str]) -> dict[str, Decimal]:
    """Build the inputs from thirteen monthly incomes and twelve balances, oldest first.

    The year-to-date figure of the first month also holds 1000 from earlier months of its year.
    """
    first_month = (last_month - 13) % 12 + 1
    accumulated = Decimal(0) if first_month == 1 else Decimal(1000)
    year_to_date: list[Decimal] = []
    for index, income in enumerate(monthly_income):
        if (first_month - 1 + index) % 12 == 0:
            accumulated = Decimal(0)
        accumulated += Decimal(income)
        year_to_date.append(accumulated)
    return {f"income_m{12 - i:02d}": value for i, value in enumerate(year_to_date)} | {
        f"balance_m{11 - i:02d}": Decimal(value) for i, value in enumerate(balances)
    }


@pytest.mark.parametrize("last_month", range(1, 13))
def test_twelve_month_income_is_the_same_in_every_calendar_month(last_month: int) -> None:
    # The oldest month (999) is outside the twelve months and must not count.
    income = ["999", *(str(value) for value in range(1, 13))]
    balances = [str(100 * value) for value in range(1, 13)]

    result = _RETURN.value(_inputs(income, last_month, balances), last_month)

    assert result == Fraction(78) / Fraction(7800, 12)


def test_december_uses_the_full_year_figure() -> None:
    inputs = {role: Decimal(100) for role in _RETURN.roles}
    inputs["income_m00"] = Decimal("0.03")
    # The other year-to-date figures cancel out.
    assert _RETURN.value(inputs, 12) == Fraction(3, 10_000)


def test_losses_give_a_negative_return() -> None:
    inputs = _inputs(["5"] + ["-1"] * 12, 7, ["48"] * 12)
    assert _RETURN.value(inputs, 7) == Fraction(-1, 4)


@pytest.mark.parametrize("balances", [["0"] * 12, ["-1"] * 12, ["11", *["-1"] * 11]])
def test_average_balance_must_be_positive(balances: list[str]) -> None:
    with pytest.raises(MetricUndefinedError, match="denominator_not_positive"):
        _RETURN.value(_inputs(["1"] * 13, 3, balances), 3)


def test_one_negative_balance_is_allowed_when_the_average_is_positive() -> None:
    inputs = _inputs(["1"] * 13, 3, ["-12", *["12"] * 11])
    assert _RETURN.value(inputs, 3) == Fraction(12, 10)


@pytest.mark.parametrize(
    ("code", "balance", "label", "phrase"),
    [
        (
            "return_on_assets",
            "total_assets",
            "Rentabilidad sobre activos (ROA)",
            "la rentabilidad sobre activos",
        ),
        (
            "return_on_equity",
            "shareholders_equity",
            "Rentabilidad sobre capital (ROE)",
            "la rentabilidad sobre capital",
        ),
    ],
)
def test_yaml_definitions_match_the_implementation(
    code: str, balance: str, label: str, phrase: str
) -> None:
    bundle = load_config_bundle(CONFIG_DIR)
    metric = next(item for item in bundle.metrics.metrics if item.code == code)

    assert metric.implementation_key == "return_on_average_balance"
    assert {item.role for item in metric.inputs} == _RETURN.roles
    assert len(metric.inputs) == 25
    for item in metric.inputs:
        kind, back = item.role.split("_m")
        assert item.period_offset_months == int(back)
        assert item.canonical_concept_code == {"income": "net_income_ytd", "balance": balance}[kind]
        assert item.reporting_scope_code == "individual_legal_entity"
        assert item.institution_code is None
    assert (metric.output.unit_code, metric.output.display_format.value) == ("ratio", "percent")
    assert display_metric_label(code, "Fallback") == label
    assert format_alert_metric_phrase_es(code, "Fallback") == phrase
    assert display_concept_label(balance) != balance


@pytest.mark.usefixtures("first_reviewed_banks")
def test_returns_are_stored_with_their_twenty_five_inputs(
    migrated_database_url: str, tmp_path: Path
) -> None:
    bank = "040012"
    overrides: dict[tuple[str, str, str, str], str] = {}
    for index, period in enumerate(_MONTHS):
        # Ten a month: 60 in June 2025, 120 in December, 60 again in June 2026.
        overrides[(period, bank, "40100013", "130")] = f"{10 * int(period[4:])}.0"
        overrides[(period, bank, "40100001", "130")] = "9999999.0" if index == 0 else "6000.0"
        overrides[(period, bank, "40100002", "130")] = "9999999.0" if index == 0 else "480.0"
    overrides[("202606", bank, "40100013", "130")] = "90.0"
    _backfill_periods(
        migrated_database_url,
        LocalArtifactStore(tmp_path),
        _MONTHS,
        later_period="202607",
        overrides=overrides,
    )

    # 150 in twelve months.
    expected = {"return_on_assets": Decimal("0.025"), "return_on_equity": Decimal("0.3125")}
    for code, value in expected.items():
        report = _calculate(migrated_database_url, _metric_by_code(code))
        assert (report.status, report.created) == ("succeeded", 4)
        # Only June 2026 has the twelve earlier months.
        assert {item.reason for item in report.skipped} <= {"missing_input"}
        assert all(item.period_end < date(2026, 6, 30) for item in report.skipped)
        assert _rows(
            migrated_database_url,
            "select o.period_end::text, o.metric_value, count(inp.reported_fact_id), "
            "count(distinct inp.reported_fact_id) from metrics.metric_observations o "
            "join metrics.metric_definition_versions v using (metric_definition_version_id) "
            "join metrics.metric_definitions d using (metric_definition_id) "
            "join registry.institutions i using (institution_id) "
            "join metrics.metric_observation_inputs inp using (metric_observation_id) "
            f"where d.metric_code = '{code}' and i.institution_code = 'bbva_mexico' "
            "group by 1, 2",
        ) == [("2026-06-30", value, 25, 25)]
