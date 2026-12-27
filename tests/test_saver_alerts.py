"""Hand-computed tests for the pure saver alert engine and its configuration."""

from __future__ import annotations

import ast
import calendar
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import yaml

from mx_bank_monitor.analytics.saver_backtest import (
    came_observations,
    load_came_public_dates,
    saver_domain_rules,
)
from mx_bank_monitor.config import (
    ConfigValidationError,
    SaverAlertsDocument,
    load_config_bundle,
    load_saver_alerts_document,
)
from mx_bank_monitor.domain.saver_alerts import (
    IcapBelowMinimumRule,
    MinimumBaseRule,
    MonthlySummaryRule,
    NicapCategoryDropRule,
    SaverAlertRuleError,
    SaverObservation,
    SofipoMissingDataRule,
    UnusualDelinquencyRiseRule,
    clean_subject_label,
    evaluate_saver_alerts,
)

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _month_ends(start_year: int, start_month: int, count: int) -> list[date]:
    months: list[date] = []
    year, month = start_year, start_month
    for _ in range(count):
        months.append(_month_end(year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return months


def _obs(
    indicator: str,
    subject_code: str,
    period_end: date,
    value: Decimal | str | None,
    *,
    category: str | None = None,
    label: str = "Institución de prueba",
    source: str = "CNBV prueba",
    public_on: date | None = None,
    base_amount: Decimal | None = None,
    base_unit: str | None = None,
    status: str | None = None,
    status_reason: str | None = None,
) -> SaverObservation:
    decimal_value = value if isinstance(value, Decimal) or value is None else Decimal(value)
    return SaverObservation(
        indicator=indicator,
        subject_code=subject_code,
        subject_label=label,
        period_end=period_end,
        value=decimal_value,
        category=category,
        source=source,
        public_on=public_on,
        base_amount=base_amount,
        base_unit=base_unit,
        verification_status=status,
        status_reason=status_reason,
    )


def _series(
    indicator: str,
    subject_code: str,
    values: list[Decimal | str | None],
    *,
    start: tuple[int, int] = (2023, 1),
    **kwargs: Any,
) -> list[SaverObservation]:
    months = _month_ends(start[0], start[1], len(values))
    return [
        _obs(indicator, subject_code, month, value, **kwargs)
        for month, value in zip(months, values, strict=True)
    ]


def _nicap_rule() -> NicapCategoryDropRule:
    return NicapCategoryDropRule(
        code="nicap_category_drop",
        definition_version=1,
        indicator="sofipo_nicap",
    )


def _icap_rule(minimum: str = "10.5") -> IcapBelowMinimumRule:
    return IcapBelowMinimumRule(
        code="icap_below_minimum",
        definition_version=1,
        indicator="bank_icap",
        minimum_percent=Decimal(minimum),
    )


def _imor_rule(
    minimum_rise: str = "0.50",
) -> UnusualDelinquencyRiseRule:
    return UnusualDelinquencyRiseRule(
        code="unusual_delinquency_rise",
        definition_version=1,
        indicator="delinquency_ratio",
        window_months=36,
        minimum_changes=12,
        minimum_rise_percentage_points=Decimal(minimum_rise),
    )


def _summary_rule(
    indicators: tuple[str, ...] = ("bank_icap", "sofipo_nicap", "delinquency_ratio"),
    *,
    icap_note_below_percent: str = "12.00",
    icap_reference_percent: str | None = "10.5",
) -> MonthlySummaryRule:
    return MonthlySummaryRule(
        code="monthly_summary",
        definition_version=1,
        indicators=indicators,
        icap_note_below_percent=Decimal(icap_note_below_percent),
        icap_reference_percent=(
            None if icap_reference_percent is None else Decimal(icap_reference_percent)
        ),
    )


def _missing_rule() -> SofipoMissingDataRule:
    return SofipoMissingDataRule(
        code="sofipo_missing_data",
        definition_version=1,
        indicator="sofipo_nicap",
    )


def _assert_warning_text(text: str, source: str = "CNBV prueba") -> None:
    assert "Si tú tienes dinero en" not in text
    assert "Es un dato para revisar: por sí solo no dice qué va a pasar." in text
    assert text.endswith(f"Fuente: {source}.")


def test_saver_alerts_module_has_no_io_or_framework_imports() -> None:
    path = REPOSITORY_ROOT / "src" / "mx_bank_monitor" / "domain" / "saver_alerts.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            imported.add(node.module)
    for forbidden_prefix in (
        "pydantic",
        "psycopg",
        "streamlit",
        "plotly",
        "httpx",
        "csv",
        "pathlib",
        "mx_bank_monitor.dashboard",
        "mx_bank_monitor.persistence",
    ):
        assert all(not name.startswith(forbidden_prefix) for name in imported)


def test_draft_rules_are_refused_outside_backtest() -> None:
    months = _month_ends(2024, 1, 2)
    observations = [
        _obs("sofipo_nicap", "027001", months[0], "120", category="1"),
        _obs("sofipo_nicap", "027001", months[1], "115", category="2"),
    ]
    with pytest.raises(SaverAlertRuleError, match="requires backtest mode"):
        evaluate_saver_alerts(observations, (_nicap_rule(),))
    result = evaluate_saver_alerts(observations, (_nicap_rule(),), backtest=True)
    assert len(result.alerts) == 1


def test_nicap_category_drop_hand_computed_and_plain_text() -> None:
    months = _month_ends(2024, 1, 4)
    observations = [
        _obs("sofipo_nicap", "027001", months[0], "120", category="1"),
        _obs("sofipo_nicap", "027001", months[1], "150", category="3"),
        _obs("sofipo_nicap", "027001", months[2], "140", category="2"),
        _obs("sofipo_nicap", "027001", months[3], None, category="4"),
    ]
    result = evaluate_saver_alerts(observations, (_nicap_rule(),), backtest=True)
    assert [alert.period_end for alert in result.alerts] == [months[1], months[3]]
    first, second = result.alerts
    assert first.alert_kind == "nicap_category_drop"
    assert first.rule_code == "nicap_category_drop"
    assert first.rule_version == 1
    assert first.previous_value == Decimal("1")
    assert first.new_value == Decimal("3")
    assert first.previous_period == months[0]
    assert first.previous_category == "1"
    assert first.new_category == "3"
    assert first.source == "CNBV prueba"
    assert first.text.startswith("Institución de prueba: la categoría NICAP")
    assert "categoría NICAP" in first.text
    assert "segura" not in first.text.lower()
    assert "fall" not in first.text.lower()
    _assert_warning_text(first.text)
    # The second alert compares with the last month that has a category, even
    # though the new month has no verified NICAP number.
    assert second.previous_category == "2"
    assert second.new_category == "4"
    assert second.new_value == Decimal("4")


def test_nicap_category_gap_names_the_previous_month() -> None:
    observations = [
        _obs("sofipo_nicap", "027001", _month_end(2024, 1), "120", category="1"),
        _obs("sofipo_nicap", "027001", _month_end(2024, 3), "90", category="3"),
    ]
    result = evaluate_saver_alerts(observations, (_nicap_rule(),), backtest=True)
    assert len(result.alerts) == 1
    alert = result.alerts[0]
    assert alert.previous_period == _month_end(2024, 1)
    assert "enero de 2024" in alert.text
    assert alert.period_end == _month_end(2024, 3)


def test_nicap_category_drop_ignores_reader_problem_rows() -> None:
    months = _month_ends(2024, 1, 4)
    observations = [
        _obs("sofipo_nicap", "027001", months[0], "120", category="1"),
        _obs(
            "sofipo_nicap",
            "027001",
            months[1],
            None,
            category="4",
            status="not_verified",
            status_reason="nicap_row_check_failed",
        ),
        _obs("sofipo_nicap", "027001", months[2], "110", category="2"),
        _obs("sofipo_nicap", "027001", months[3], "100", category="3"),
    ]
    result = evaluate_saver_alerts(observations, (_nicap_rule(),), backtest=True)
    assert [
        (alert.period_end, alert.previous_category, alert.new_category) for alert in result.alerts
    ] == [(months[2], "1", "2"), (months[3], "2", "3")]
    assert result.exclusion_count("reader_problem_status") == 1


def test_category_zero_and_none_are_counted_exclusions() -> None:
    months = _month_ends(2024, 1, 4)
    observations = [
        _obs("sofipo_nicap", "027001", months[0], "120", category="1"),
        _obs("sofipo_nicap", "027001", months[1], None, category="0"),
        _obs("sofipo_nicap", "027001", months[2], None, category=None),
        _obs("sofipo_nicap", "027001", months[3], "90", category="2"),
    ]
    result = evaluate_saver_alerts(observations, (_nicap_rule(),), backtest=True)
    assert len(result.alerts) == 1
    alert = result.alerts[0]
    assert alert.period_end == months[3]
    assert alert.previous_period == months[0]
    assert alert.previous_category == "1"
    assert alert.new_category == "2"
    assert result.exclusion_count("category_0_undefined") == 1
    assert result.exclusion_count("category_missing") == 1


def test_icap_crossing_limits_and_gap() -> None:
    rule = _icap_rule()
    months = _month_ends(2024, 1, 3)
    at_limit_then_below = [
        _obs("bank_icap", "bank_a", months[0], "10.50"),
        _obs("bank_icap", "bank_a", months[1], "10.499"),
    ]
    result = evaluate_saver_alerts(at_limit_then_below, (rule,), backtest=True)
    assert len(result.alerts) == 1
    alert = result.alerts[0]
    assert alert.alert_kind == "icap_below_minimum"
    assert alert.rule_code == "icap_below_minimum"
    assert alert.previous_value == Decimal("10.50")
    assert alert.new_value == Decimal("10.499")
    assert alert.previous_period == months[0]
    assert alert.text.startswith("Institución de prueba: su ICAP bajó")
    assert (
        "El ICAP mide cuánto capital propio tiene el banco frente al riesgo de lo que "
        "presta e invierte. Quedó por debajo de la referencia general de 10.5%; a los "
        "bancos más grandes se les pide más."
    ) in alert.text
    assert "Este aviso sale" not in alert.text
    assert "nivel candidato" not in alert.text
    assert "segura" not in alert.text.lower()
    assert "fall" not in alert.text.lower()
    _assert_warning_text(alert.text)

    exactly_limit = [
        _obs("bank_icap", "bank_a", months[0], "10.50"),
        _obs("bank_icap", "bank_a", months[1], "10.50"),
    ]
    assert evaluate_saver_alerts(exactly_limit, (rule,), backtest=True).alerts == ()

    above_to_exact = [
        _obs("bank_icap", "bank_a", months[0], "10.75"),
        _obs("bank_icap", "bank_a", months[1], "10.50"),
    ]
    assert evaluate_saver_alerts(above_to_exact, (rule,), backtest=True).alerts == ()

    below_to_below = [
        _obs("bank_icap", "bank_a", months[0], "10.40"),
        _obs("bank_icap", "bank_a", months[1], "10.20"),
        _obs("bank_icap", "bank_a", months[2], "10.00"),
    ]
    assert evaluate_saver_alerts(below_to_below, (rule,), backtest=True).alerts == ()

    cross_then_stay_below = [
        _obs("bank_icap", "bank_a", months[0], "10.50"),
        _obs("bank_icap", "bank_a", months[1], "10.40"),
        _obs("bank_icap", "bank_a", months[2], "10.30"),
    ]
    cross_result = evaluate_saver_alerts(cross_then_stay_below, (rule,), backtest=True)
    assert [alert.period_end for alert in cross_result.alerts] == [months[1]]

    gap = [
        _obs("bank_icap", "bank_a", _month_end(2024, 1), "10.75"),
        _obs("bank_icap", "bank_a", _month_end(2024, 3), "10.40"),
    ]
    gap_result = evaluate_saver_alerts(gap, (rule,), backtest=True)
    assert len(gap_result.alerts) == 1
    assert gap_result.alerts[0].previous_period == _month_end(2024, 1)
    assert "enero de 2024" in gap_result.alerts[0].text


def _baseline_12_changes() -> list[str]:
    values = [Decimal("0.10")]
    for index in range(1, 13):
        values.append(Decimal("0.10") + Decimal(index) * Decimal("0.001"))
    return [str(item) for item in values]


def test_imor_unusual_rise_hand_computed_and_limits() -> None:
    rule = _imor_rule()
    base = _baseline_12_changes()
    # 12 earlier changes of +0.001, current rise +0.008 (0.80 pp).
    values = [*base, "0.120"]
    observations = _series("delinquency_ratio", "bank_a", values, start=(2024, 1))
    result = evaluate_saver_alerts(observations, (rule,), backtest=True)
    assert len(result.alerts) == 1
    alert = result.alerts[0]
    assert alert.period_end == _month_ends(2024, 1, 14)[13]
    assert alert.previous_value == Decimal("0.112")
    assert alert.new_value == Decimal("0.120")
    assert alert.previous_period == _month_ends(2024, 1, 14)[12]
    assert "IMOR" in alert.text
    assert "puntos porcentuales" in alert.text
    assert alert.text.startswith("Institución de prueba: su índice de morosidad")
    assert "segura" not in alert.text.lower()
    assert "fall" not in alert.text.lower()
    _assert_warning_text(alert.text)

    # Exactly 0.50 percentage points (0.005 ratio) fires; 0.49 pp does not.
    exact_min = _series(
        "delinquency_ratio",
        "bank_a",
        [*base, "0.117"],
        start=(2024, 1),
    )
    assert len(evaluate_saver_alerts(exact_min, (rule,), backtest=True).alerts) == 1
    below_min = _series(
        "delinquency_ratio",
        "bank_a",
        [*base, "0.1169"],
        start=(2024, 1),
    )
    assert evaluate_saver_alerts(below_min, (rule,), backtest=True).alerts == ()


def test_imor_equal_rise_does_not_fire_and_strictly_larger_does() -> None:
    rule = _imor_rule()
    # Twelve earlier changes: first +0.008, then eleven +0.001.
    values = [Decimal("0.10"), Decimal("0.108")]
    for _ in range(11):
        values.append(values[-1] + Decimal("0.001"))
    equal_values = [*[str(item) for item in values], str(values[-1] + Decimal("0.008"))]
    equal_obs = _series("delinquency_ratio", "bank_a", equal_values, start=(2024, 1))
    assert evaluate_saver_alerts(equal_obs, (rule,), backtest=True).alerts == ()
    larger_values = [
        *[str(item) for item in values],
        str(values[-1] + Decimal("0.0081")),
    ]
    larger_obs = _series("delinquency_ratio", "bank_a", larger_values, start=(2024, 1))
    assert len(evaluate_saver_alerts(larger_obs, (rule,), backtest=True).alerts) == 1


def test_imor_requires_12_earlier_changes_not_11() -> None:
    rule = _imor_rule()
    eleven_base = [Decimal("0.10") + Decimal(index) * Decimal("0.001") for index in range(12)]
    eleven_obs = _series(
        "delinquency_ratio",
        "bank_a",
        [*[str(item) for item in eleven_base], "0.13"],
        start=(2024, 1),
    )
    assert evaluate_saver_alerts(eleven_obs, (rule,), backtest=True).alerts == ()
    twelve_base = _baseline_12_changes()
    twelve_obs = _series(
        "delinquency_ratio",
        "bank_a",
        [*twelve_base, "0.13"],
        start=(2024, 1),
    )
    assert len(evaluate_saver_alerts(twelve_obs, (rule,), backtest=True).alerts) == 1


def test_imor_requires_consecutive_months_for_current_change() -> None:
    rule = _imor_rule()
    months = _month_ends(2024, 1, 15)
    base = _baseline_12_changes()
    observations = [
        _obs("delinquency_ratio", "bank_a", months[index], value)
        for index, value in enumerate(base)
    ]
    # Skip month 13 (index 13); month 14 has a big rise but no immediate previous month.
    observations.append(_obs("delinquency_ratio", "bank_a", months[14], "0.20"))
    result = evaluate_saver_alerts(observations, (rule,), backtest=True)
    assert result.alerts == ()


def _imor_series_with_big_change_ending_at(index_of_big_change: int) -> list[str]:
    values = [Decimal("1.000")]
    for index in range(1, 40):
        if index == 39:
            change = Decimal("0.006")
        elif index == index_of_big_change:
            change = Decimal("0.008")
        else:
            change = Decimal("0.001")
        values.append(values[-1] + change)
    return [str(item) for item in values]


def test_imor_window_includes_t_minus_36_and_excludes_t_minus_37() -> None:
    rule = _imor_rule()
    # Target month is index 39 (change ending there). T-36 is index 3, T-37 is index 2.
    blocked = _series(
        "delinquency_ratio",
        "bank_a",
        _imor_series_with_big_change_ending_at(3),
        start=(2022, 1),
    )
    assert evaluate_saver_alerts(blocked, (rule,), backtest=True).alerts == ()
    outside = _series(
        "delinquency_ratio",
        "bank_a",
        _imor_series_with_big_change_ending_at(2),
        start=(2022, 1),
    )
    result = evaluate_saver_alerts(outside, (rule,), backtest=True)
    assert len(result.alerts) == 1
    assert result.alerts[0].period_end == _month_end(2025, 4)


def test_hidden_minimum_base_is_neither_alerted_nor_compared() -> None:
    rule = _imor_rule()
    summary = _summary_rule(("delinquency_ratio",))
    base_rule = MinimumBaseRule(
        indicator="delinquency_ratio",
        minimum_amount=Decimal("250000000"),
        unit_code="MXN",
    )
    base = _baseline_12_changes()
    observations = _series(
        "delinquency_ratio",
        "bank_a",
        base,
        start=(2024, 1),
        base_amount=Decimal("300000000"),
        base_unit="MXN",
    )
    hidden_month = _month_end(2025, 2)
    # Hidden current value would otherwise be a big unusual rise.
    observations.append(
        _obs(
            "delinquency_ratio",
            "bank_a",
            hidden_month,
            "0.30",
            base_amount=Decimal("100000000"),
            base_unit="MXN",
        )
    )
    # Next visible month is a gap because the hidden month is not compared.
    observations.append(
        _obs(
            "delinquency_ratio",
            "bank_a",
            _month_end(2025, 3),
            "0.35",
            base_amount=Decimal("300000000"),
            base_unit="MXN",
        )
    )
    result = evaluate_saver_alerts(
        observations,
        (rule, summary),
        backtest=True,
        minimum_bases=(base_rule,),
    )
    warning_alerts = [alert for alert in result.alerts if alert.alert_kind != "monthly_summary"]
    assert not warning_alerts
    assert result.exclusion_count("hidden_low_base") == 1
    assert all(
        alert.period_end != hidden_month
        for alert in result.alerts
        if alert.alert_kind == "monthly_summary"
    )
    # A value equal to the limit is visible (documented dashboard behavior).
    equal_limit = _series(
        "delinquency_ratio",
        "bank_a",
        [*base, "0.120"],
        start=(2024, 1),
        base_amount=Decimal("250000000"),
        base_unit="MXN",
    )
    assert (
        len(
            evaluate_saver_alerts(
                equal_limit,
                (rule,),
                backtest=True,
                minimum_bases=(base_rule,),
            ).alerts
        )
        == 1
    )


def test_monthly_summary_is_a_digest_with_previous_value_and_month() -> None:
    observations = [
        _obs("sofipo_nicap", "027001", _month_end(2024, 1), "120", category="1"),
        _obs("sofipo_nicap", "027001", _month_end(2024, 2), "110", category="2"),
        _obs("sofipo_nicap", "027001", _month_end(2024, 4), "105", category="2"),
    ]
    result = evaluate_saver_alerts(observations, (_summary_rule(("sofipo_nicap",)),), backtest=True)
    assert len(result.alerts) == 3
    assert all(alert.alert_kind == "monthly_summary" for alert in result.alerts)
    first, second, third = result.alerts
    assert first.previous_value is None
    assert first.previous_period is None
    assert "No hay un valor anterior" in first.text
    assert second.previous_value == Decimal("120")
    assert second.previous_period == _month_end(2024, 1)
    assert "enero de 2024" in second.text
    assert third.previous_value == Decimal("110")
    assert third.previous_period == _month_end(2024, 2)
    assert "febrero de 2024" in third.text
    assert third.new_value == Decimal("105")
    assert third.text.startswith("Institución de prueba: en abril de 2024")
    assert "Categoría NICAP: 2" in third.text
    assert "Si tú tienes dinero en" not in third.text


def test_truncation_invariance_up_to_month_t() -> None:
    rules = (_nicap_rule(), _icap_rule(), _imor_rule(), _summary_rule())
    months = _month_ends(2024, 1, 16)
    observations: list[SaverObservation] = []
    # NICAP has a drop and a recovery.
    categories = ["1", "1", "2", "1", "2", "2", "1", "1", "1", "1", "1", "1", "1", "1", "1", "1"]
    for month, category in zip(months, categories, strict=True):
        observations.append(_obs("sofipo_nicap", "027001", month, "100", category=category))
    icap_values = [
        "13",
        "12.5",
        "10.4",
        "12.2",
        "13",
        "12",
        "10.2",
        "12.4",
        "13",
        "13",
        "13",
        "13",
        "13",
        "13",
        "13",
        "13",
    ]
    for month, value in zip(months, icap_values, strict=True):
        observations.append(_obs("bank_icap", "bank_a", month, value))
    base = [Decimal("0.10")]
    for index in range(1, 16):
        base.append(Decimal("0.10") + Decimal(index) * Decimal("0.001"))
    base[-1] = base[-2] + Decimal("0.01")
    for month, value in zip(months, base, strict=True):
        observations.append(_obs("delinquency_ratio", "bank_a", month, value))

    full = evaluate_saver_alerts(observations, rules, backtest=True)
    cutoff = months[10]
    truncated = evaluate_saver_alerts(
        [item for item in observations if item.period_end <= cutoff],
        rules,
        backtest=True,
    )
    assert truncated.alerts == tuple(alert for alert in full.alerts if alert.period_end <= cutoff)


def test_public_date_replay_ignores_older_months_arriving_later() -> None:
    months = _month_ends(2024, 1, 8)
    observations = [
        # First proven category: January 2024 category 2 public on 2024-04-11.
        _obs(
            "sofipo_nicap",
            "027038",
            months[0],
            "120.9",
            category="2",
            public_on=date(2024, 4, 11),
        ),
        # May 2024 category 1 improves the newest public month.
        _obs(
            "sofipo_nicap",
            "027038",
            months[4],
            "100.9",
            category="1",
            public_on=date(2024, 7, 8),
        ),
        # March 2024 category 4 becomes public later (2024-09-01): must be ignored.
        _obs(
            "sofipo_nicap",
            "027038",
            months[2],
            "80",
            category="4",
            public_on=date(2024, 9, 1),
        ),
        # June 2024 has no public date: must not be used.
        _obs(
            "sofipo_nicap",
            "027038",
            months[5],
            "70",
            category="4",
            public_on=None,
        ),
        # August 2024 category 2 becomes public 2024-10-08 and is newer than May.
        _obs(
            "sofipo_nicap",
            "027038",
            months[7],
            "111.9",
            category="2",
            public_on=date(2024, 10, 8),
        ),
    ]
    result = evaluate_saver_alerts(
        observations,
        (_nicap_rule(),),
        mode="public_date",
        backtest=True,
    )
    assert len(result.alerts) == 1
    alert = result.alerts[0]
    assert alert.period_end == months[7]
    assert alert.public_on == date(2024, 10, 8)
    assert alert.previous_period == months[4]
    assert alert.previous_category == "1"
    assert alert.new_category == "2"
    assert result.exclusion_count("out_of_order_ignored") == 1
    assert result.exclusion_count("missing_public_date") == 1


def test_came_public_dates_and_public_replay() -> None:
    config_dir = REPOSITORY_ROOT / "config"
    bundle = load_config_bundle(config_dir)
    assert len(bundle.saver_alerts.rules) == 5
    assert bundle.saver_alerts.excluded_subject_codes == ("banca_multiple_total",)
    assert all(rule.lifecycle.value == "draft" for rule in bundle.saver_alerts.rules)
    assert [rule.code for rule in bundle.saver_alerts.rules] == [
        "nicap_category_drop",
        "icap_below_minimum",
        "unusual_delinquency_rise",
        "sofipo_missing_data",
        "monthly_summary",
    ]
    came_items, came_loader_exclusions = load_came_public_dates(
        config_dir / "came_public_dates.csv"
    )
    assert len(came_items) == 17
    assert came_loader_exclusions == {}
    by_month = {item.month_end: item for item in came_items}
    january = by_month[_month_end(2024, 1)]
    assert january.first_public_date == date(2024, 4, 11)
    assert january.date_status == "inferred"
    december = by_month[_month_end(2024, 12)]
    assert december.first_public_date == date(2025, 4, 23)
    assert december.date_status == "inferred"
    came_obs, _ = came_observations(came_items)
    rules = saver_domain_rules(bundle.saver_alerts)
    nicap_rules = tuple(rule for rule in rules if isinstance(rule, NicapCategoryDropRule))
    result = evaluate_saver_alerts(
        came_obs,
        nicap_rules,
        mode="public_date",
        backtest=True,
    )
    assert [alert.public_on for alert in result.alerts] == [
        date(2024, 10, 8),
        date(2024, 12, 9),
        date(2025, 4, 23),
    ]
    assert all(
        alert.subject_label == "Consejo de Asistencia al Microemprendedor (CAME)"
        for alert in result.alerts
    )
    assert [
        (date(2025, 6, 13) - alert.public_on).days
        for alert in result.alerts
        if alert.public_on is not None
    ] == [248, 186, 51]
    assert result.exclusion_count("out_of_order_ignored") == 7


def test_clean_subject_label_strips_pdf_footnotes_only() -> None:
    assert clean_subject_label("CAME 3/") == "CAME"
    assert clean_subject_label("Auxi 5/") == "Auxi"
    assert clean_subject_label("CAME3/") == "CAME"
    assert clean_subject_label("Auxi ⁶/") == "Auxi"
    assert (
        clean_subject_label("Consejo de Asistencia al Microemprendedor (CAME) 4/")
        == "Consejo de Asistencia al Microemprendedor (CAME)"
    )
    assert clean_subject_label("Financiera del Sector Social /10") == "Financiera del Sector Social"
    assert clean_subject_label("Acción y Evolución *** 3/") == "Acción y Evolución"
    assert clean_subject_label("Banco 2024") == "Banco 2024"
    assert clean_subject_label("Financiera 2000, S.A.") == "Financiera 2000, S.A."
    assert clean_subject_label("Banco 3") == "Banco 3"


def test_icap_text_uses_rule_minimum_level() -> None:
    rule = _icap_rule(minimum="10.0")
    observations = [
        _obs("bank_icap", "bank_a", _month_end(2024, 1), "10", label="Auxi 5/"),
        _obs("bank_icap", "bank_a", _month_end(2024, 2), "9.4", label="Auxi 5/"),
    ]
    alert = evaluate_saver_alerts(observations, (rule,), backtest=True).alerts[0]
    assert alert.subject_label == "Auxi"
    assert alert.text.startswith("Auxi: su ICAP bajó")
    assert "Quedó por debajo de la referencia general de 10%;" in alert.text
    assert "Este aviso sale" not in alert.text
    assert "nivel candidato" not in alert.text
    assert "referencia grandes bancos" not in alert.text
    _assert_warning_text(alert.text)


def test_monthly_summary_icap_notes_limits_and_config_reference() -> None:
    rule = _summary_rule(("bank_icap",))
    months = _month_ends(2024, 1, 4)
    observations = [
        _obs("bank_icap", "bank_a", months[0], "12.00"),
        _obs("bank_icap", "bank_a", months[1], "11.99"),
        _obs("bank_icap", "bank_a", months[2], "10.50"),
        _obs("bank_icap", "bank_a", months[3], "10.49"),
    ]
    result = evaluate_saver_alerts(observations, (rule,), backtest=True)
    assert len(result.alerts) == 4
    exact_12, below_12, exact_reference, below_reference = result.alerts
    assert all(alert.alert_kind == "monthly_summary" for alert in result.alerts)
    assert "Está por debajo" not in exact_12.text
    note_below_12 = "Está por debajo de 12%, cerca de la referencia general de 10.5%."
    note_below_reference = "Está por debajo de la referencia general de 10.5%."
    assert below_12.text.endswith(note_below_12)
    assert exact_reference.text.endswith(note_below_12)
    assert below_reference.text.endswith(note_below_reference)
    assert note_below_12 not in below_reference.text
    assert all("Es un dato para revisar" not in alert.text for alert in result.alerts)

    custom = _summary_rule(
        ("bank_icap",),
        icap_note_below_percent="11.50",
        icap_reference_percent="9.5",
    )
    custom_observations = [
        _obs("bank_icap", "bank_b", months[0], "11.50"),
        _obs("bank_icap", "bank_b", months[1], "11.49"),
        _obs("bank_icap", "bank_b", months[2], "9.49"),
    ]
    custom_alerts = evaluate_saver_alerts(custom_observations, (custom,), backtest=True).alerts
    assert "Está por debajo de 11%" not in custom_alerts[0].text
    assert custom_alerts[1].text.endswith(
        "Está por debajo de 11.5%, cerca de la referencia general de 9.5%."
    )
    assert custom_alerts[2].text.endswith("Está por debajo de la referencia general de 9.5%.")


def test_summary_nicap_above_one_thousand_reads_mas_de() -> None:
    observations = [
        _obs("sofipo_nicap", "027001", _month_end(2024, 1), "1190573.00", category="1"),
        _obs("sofipo_nicap", "027002", _month_end(2024, 1), "1000", category="1"),
    ]
    result = evaluate_saver_alerts(observations, (_summary_rule(("sofipo_nicap",)),), backtest=True)
    texts = {alert.subject_code: alert.text for alert in result.alerts}
    assert "más de 1,000%" in texts["027001"]
    assert "1,190,573.00%" not in texts["027001"]
    assert "1,000.00%" in texts["027002"]
    assert "más de 1,000%" not in texts["027002"]


def test_missing_data_alerts_once_per_gap_and_repeats_after_return() -> None:
    months = _month_ends(2024, 1, 5)
    observations: list[SaverObservation] = []
    for code, label in (("027001", "Uno"), ("027002", "Dos"), ("027003", "Tres")):
        for index, month in enumerate(months):
            if code == "027001" and index in (1, 4):
                observations.append(
                    _obs(
                        "sofipo_nicap",
                        code,
                        month,
                        None,
                        category="",
                        label=label,
                        status="not_available",
                        status_reason="nicap=n.d.",
                    )
                )
            else:
                observations.append(
                    _obs("sofipo_nicap", code, month, "120", category="1", label=label)
                )
    result = evaluate_saver_alerts(observations, (_missing_rule(),), backtest=True)
    assert len(result.alerts) == 2
    first, second = result.alerts
    assert first.period_end == months[1]
    assert first.previous_period == months[0]
    assert first.previous_value == Decimal("120")
    assert first.previous_category == "1"
    assert first.new_value is None
    assert first.text.startswith("Uno: la CNBV no muestra su nivel de capital de febrero de 2024.")
    assert "El último nivel fue categoría 1, 120.00% en enero de 2024." in first.text
    _assert_warning_text(first.text)
    assert second.period_end == months[4]


def test_missing_data_requires_at_least_half_of_sofipos_with_category() -> None:
    months = _month_ends(2024, 1, 2)
    observations = [
        _obs("sofipo_nicap", code, months[0], "120", category="1", label=code)
        for code in ("027001", "027002", "027003")
    ] + [
        _obs("sofipo_nicap", code, months[1], None, category="", label=code)
        for code in ("027001", "027002", "027003")
    ]
    result = evaluate_saver_alerts(observations, (_missing_rule(),), backtest=True)
    assert result.alerts == ()


def test_missing_data_alerts_when_exactly_half_of_sofipos_have_category() -> None:
    months = _month_ends(2024, 1, 2)
    observations = [
        _obs("sofipo_nicap", code, months[0], "120", category="1", label=code)
        for code in ("027001", "027002", "027003", "027004")
    ] + [
        _obs("sofipo_nicap", "027002", months[1], "120", category="1", label="B"),
        _obs("sofipo_nicap", "027003", months[1], "120", category="1", label="C"),
        _obs("sofipo_nicap", "027001", months[1], None, category="", label="A"),
        _obs("sofipo_nicap", "027004", months[1], None, category="", label="D"),
    ]
    result = evaluate_saver_alerts(observations, (_missing_rule(),), backtest=True)
    assert [(alert.subject_code, alert.period_end) for alert in result.alerts] == [
        ("027001", months[1]),
        ("027004", months[1]),
    ]


def test_missing_data_alerts_once_for_multi_month_gap() -> None:
    months = _month_ends(2024, 1, 5)
    observations: list[SaverObservation] = []
    for code in ("027002", "027003"):
        for month in months:
            observations.append(_obs("sofipo_nicap", code, month, "120", category="1", label=code))
    observations.append(_obs("sofipo_nicap", "027001", months[0], "120", category="1"))
    observations.append(_obs("sofipo_nicap", "027001", months[1], None, category=""))
    observations.append(_obs("sofipo_nicap", "027001", months[2], None, category=""))
    observations.append(_obs("sofipo_nicap", "027001", months[3], "120", category="1"))
    observations.append(_obs("sofipo_nicap", "027001", months[4], None, category=""))
    result = evaluate_saver_alerts(observations, (_missing_rule(),), backtest=True)
    assert [(alert.subject_code, alert.period_end) for alert in result.alerts] == [
        ("027001", months[1]),
        ("027001", months[4]),
    ]


def test_excluded_subject_codes_are_removed_before_rules_and_digests() -> None:
    months = _month_ends(2024, 1, 2)
    observations = [
        _obs("bank_icap", "bank_a", months[0], "11.0"),
        _obs("bank_icap", "bank_a", months[1], "10.4"),
        _obs("bank_icap", "banca_multiple_total", months[0], "11.0"),
        _obs("bank_icap", "banca_multiple_total", months[1], "10.4"),
    ]
    result = evaluate_saver_alerts(
        observations,
        (_icap_rule(), _summary_rule(("bank_icap",))),
        backtest=True,
        excluded_subject_codes=("banca_multiple_total",),
    )
    assert all(alert.subject_code == "bank_a" for alert in result.alerts)
    assert sum(alert.alert_kind == "icap_below_minimum" for alert in result.alerts) == 1
    assert sum(alert.alert_kind == "monthly_summary" for alert in result.alerts) == 2
    assert result.exclusion_count("excluded_subject_code") == 2


def test_reader_problem_status_is_counted_and_never_alerts() -> None:
    months = _month_ends(2024, 1, 2)
    observations = [
        _obs("sofipo_nicap", code, months[0], "120", category="1", label=code)
        for code in ("027001", "027002", "027003")
    ] + [
        _obs(
            "sofipo_nicap",
            "027001",
            months[1],
            None,
            category="",
            label="027001",
            status="not_verified",
            status_reason="nicap_row_check_failed",
        ),
        _obs(
            "sofipo_nicap",
            "027002",
            months[1],
            None,
            category="",
            label="027002",
            status="verified",
            status_reason="nicap_row_check_failed",
        ),
        _obs("sofipo_nicap", "027003", months[1], "120", category="1", label="027003"),
    ]
    result = evaluate_saver_alerts(observations, (_missing_rule(),), backtest=True)
    assert result.alerts == ()
    assert result.exclusion_count("reader_problem_status") == 2


def _valid_saver_documents() -> dict[str, Any]:
    return {
        "schema_version": 2,
        "rules": [
            {
                "code": "nicap_category_drop",
                "definition_version": 1,
                "label": "Caída de categoría NICAP",
                "lifecycle": "draft",
                "kind": "nicap_category_drop",
                "indicator": "sofipo_nicap",
                "valid_categories": ["1", "2", "3", "4"],
                "methodology_description": "Prueba de configuración.",
            }
        ],
    }


def test_saver_alerts_config_validation(tmp_path: Path) -> None:
    path = tmp_path / "saver_alerts.yml"
    path.write_text(yaml.safe_dump(_valid_saver_documents(), sort_keys=False), encoding="utf-8")
    loaded = load_saver_alerts_document(path)
    assert [rule.code for rule in loaded.rules] == ["nicap_category_drop"]

    invalid_category = _valid_saver_documents()
    invalid_category["rules"][0]["valid_categories"] = ["0", "1"]
    path.write_text(yaml.safe_dump(invalid_category), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="valid_categories"):
        load_saver_alerts_document(path)

    extra_field = _valid_saver_documents()
    extra_field["rules"][0]["secret"] = "must-not-be-accepted"
    path.write_text(yaml.safe_dump(extra_field), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
        load_saver_alerts_document(path)

    icap_rule = {
        "code": "icap_below_minimum",
        "definition_version": 1,
        "label": "ICAP por debajo de 10.5%",
        "lifecycle": "draft",
        "kind": "icap_below_minimum",
        "indicator": "bank_icap",
        "minimum_percent": "10.5",
        "methodology_description": "Prueba.",
    }
    summary_rule = {
        "code": "monthly_summary",
        "definition_version": 1,
        "label": "Resumen mensual",
        "lifecycle": "draft",
        "kind": "monthly_summary",
        "indicators": ["bank_icap"],
        "icap_note_below_percent": "12.00",
        "methodology_description": "Prueba.",
    }
    valid_new_rules = _valid_saver_documents()
    valid_new_rules["rules"] = [icap_rule, summary_rule]
    path.write_text(yaml.safe_dump(valid_new_rules), encoding="utf-8")
    loaded_new = load_saver_alerts_document(path)
    assert [rule.code for rule in loaded_new.rules] == ["icap_below_minimum", "monthly_summary"]
    assert loaded_new.rules[0].minimum_percent == Decimal("10.5")
    assert loaded_new.rules[1].icap_note_below_percent == Decimal("12.00")

    old_icap_fields = _valid_saver_documents()
    old_icap_fields["rules"] = [
        {
            **icap_rule,
            "threshold_percent": "12.00",
            "general_reference_percent": "10.5",
        }
    ]
    path.write_text(yaml.safe_dump(old_icap_fields), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="threshold_percent"):
        load_saver_alerts_document(path)

    missing_icap_minimum = _valid_saver_documents()
    missing_icap_minimum["rules"] = [
        {key: value for key, value in icap_rule.items() if key != "minimum_percent"}
    ]
    path.write_text(yaml.safe_dump(missing_icap_minimum), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="minimum_percent"):
        load_saver_alerts_document(path)

    invalid_icap_minimum = _valid_saver_documents()
    invalid_icap_minimum["rules"] = [{**icap_rule, "minimum_percent": "0"}]
    path.write_text(yaml.safe_dump(invalid_icap_minimum), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="minimum_percent"):
        load_saver_alerts_document(path)

    missing_summary_note = _valid_saver_documents()
    missing_summary_note["rules"] = [
        {key: value for key, value in summary_rule.items() if key != "icap_note_below_percent"}
    ]
    path.write_text(yaml.safe_dump(missing_summary_note), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="icap_note_below_percent"):
        load_saver_alerts_document(path)

    invalid_summary_note = _valid_saver_documents()
    invalid_summary_note["rules"] = [{**summary_rule, "icap_note_below_percent": "0"}]
    path.write_text(yaml.safe_dump(invalid_summary_note), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="icap_note_below_percent"):
        load_saver_alerts_document(path)

    extra_summary_field = _valid_saver_documents()
    extra_summary_field["rules"] = [{**summary_rule, "threshold_percent": "12.00"}]
    path.write_text(yaml.safe_dump(extra_summary_field), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="Extra inputs are not permitted"):
        load_saver_alerts_document(path)

    duplicate = _valid_saver_documents()
    duplicate["rules"].append(dict(duplicate["rules"][0]))
    path.write_text(yaml.safe_dump(duplicate), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="duplicate saver alert rule code"):
        load_saver_alerts_document(path)

    excluded = _valid_saver_documents()
    excluded["excluded_subject_codes"] = ["banca_multiple_total"]
    path.write_text(yaml.safe_dump(excluded), encoding="utf-8")
    loaded_excluded = load_saver_alerts_document(path)
    assert loaded_excluded.excluded_subject_codes == ("banca_multiple_total",)

    duplicate_excluded = _valid_saver_documents()
    duplicate_excluded["excluded_subject_codes"] = [
        "banca_multiple_total",
        "banca_multiple_total",
    ]
    path.write_text(yaml.safe_dump(duplicate_excluded), encoding="utf-8")
    with pytest.raises(ConfigValidationError, match="duplicate excluded subject code"):
        load_saver_alerts_document(path)


def test_missing_data_says_when_the_sofipo_left_the_table() -> None:
    months = _month_ends(2024, 1, 2)
    observations = [
        _obs("sofipo_nicap", code, months[0], "120", category="1", label=code)
        for code in ("027001", "027002", "027003")
    ] + [
        _obs("sofipo_nicap", code, months[1], "120", category="1", label=code)
        for code in ("027002", "027003")
    ]
    (alert,) = evaluate_saver_alerts(observations, (_missing_rule(),), backtest=True).alerts
    assert alert.subject_code == "027001"
    assert "ya no aparece en la tabla de SOFIPOs de la CNBV de febrero de 2024" in alert.text
    assert "cambió de licencia" in alert.text
    assert "Fuente del último nivel:" in alert.text
    assert "no muestra su nivel" not in alert.text


@pytest.mark.parametrize("note_level", ["10", "10.5"])
def test_config_refuses_a_digest_note_at_or_below_the_reference(note_level: str) -> None:
    document = yaml.safe_load(
        (REPOSITORY_ROOT / "config" / "saver_alerts.yml").read_text(encoding="utf-8")
    )
    for rule in document["rules"]:
        if rule["kind"] == "monthly_summary":
            rule["icap_note_below_percent"] = note_level
    with pytest.raises(ValueError, match="icap_note_below_percent must be greater"):
        SaverAlertsDocument.model_validate_json(json.dumps(document))


def test_config_refuses_a_bank_capital_digest_without_its_rule() -> None:
    document = yaml.safe_load(
        (REPOSITORY_ROOT / "config" / "saver_alerts.yml").read_text(encoding="utf-8")
    )
    document["rules"] = [r for r in document["rules"] if r["kind"] != "icap_below_minimum"]
    with pytest.raises(ValueError, match="requires the icap_below_minimum rule"):
        SaverAlertsDocument.model_validate_json(json.dumps(document))
