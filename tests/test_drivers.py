"""Unit tests for pure midpoint ratio input driver calculations (ADR 0021)."""

from __future__ import annotations

import ast
import inspect
from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import pytest

from mx_bank_monitor.config.loader import load_analytics_document
from mx_bank_monitor.config.models import analytics_definition_hash
from mx_bank_monitor.domain import drivers as drivers_module
from mx_bank_monitor.domain.drivers import (
    DriverInputFact,
    DriverObservation,
    calculate_ratio_input_effects,
    previous_month_end,
)


def _obs(
    period_end: date,
    metric_value: str,
    inputs: tuple[DriverInputFact, ...],
    *,
    comparability: str = "EXACT",
    version: int = 1,
    observation_id: int = 1,
) -> DriverObservation:
    return DriverObservation(
        period_end=period_end,
        metric_value=Decimal(metric_value),
        comparability=comparability,
        metric_definition_version=version,
        metric_observation_id=observation_id,
        inputs=inputs,
    )


def test_drivers_module_has_no_pydantic_db_or_dashboard_imports() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "mx_bank_monitor"
        / "domain"
        / "drivers.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    forbidden = ("pydantic", "psycopg", "streamlit", "plotly", "mx_bank_monitor.dashboard")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith(forbidden)


def test_previous_month_end_handles_year_and_leap_year_boundaries() -> None:
    assert previous_month_end(date(2026, 1, 31)) == date(2025, 12, 31)
    assert previous_month_end(date(2024, 3, 31)) == date(2024, 2, 29)
    assert previous_month_end(date(2025, 3, 31)) == date(2025, 2, 28)
    assert previous_month_end(date(2026, 6, 30)) == date(2026, 5, 31)


def test_exact_fraction_sum_for_positive_and_negative_ratio_changes() -> None:
    prev = _obs(
        date(2026, 5, 31),
        "0.5",
        (
            DriverInputFact(
                "numerator", "gross_loans", Decimal("100"), "bank_a", date(2026, 5, 31)
            ),
            DriverInputFact(
                "denominator", "traditional_deposits", Decimal("200"), "bank_a", date(2026, 5, 31)
            ),
        ),
        observation_id=10,
    )
    curr = _obs(
        date(2026, 6, 30),
        "0.6",
        (
            DriverInputFact(
                "numerator", "gross_loans", Decimal("150"), "bank_a", date(2026, 6, 30)
            ),
            DriverInputFact(
                "denominator", "traditional_deposits", Decimal("250"), "bank_a", date(2026, 6, 30)
            ),
        ),
        observation_id=11,
    )

    result = calculate_ratio_input_effects(
        (prev, curr),
        date(2026, 6, 30),
        numerator_role="numerator",
        denominator_role="denominator",
    )

    assert result.reason is None
    assert result.previous_period == date(2026, 5, 31)
    assert result.current_period == date(2026, 6, 30)
    assert result.numerator_effect == Fraction(9, 40)
    assert result.denominator_effect == Fraction(-1, 8)
    assert result.total_change == Fraction(1, 10)
    assert result.numerator_effect + result.denominator_effect == result.total_change
    assert result.metric_observation_ids == (10, 11)
    assert result.previous_numerator == prev.inputs[0]
    assert result.previous_denominator == prev.inputs[1]
    assert result.current_numerator == curr.inputs[0]
    assert result.current_denominator == curr.inputs[1]

    # Negative change reverses both effects exactly.
    prev_neg = _obs(
        date(2026, 5, 31),
        "0.6",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("150")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("250")),
        ),
        observation_id=20,
    )
    curr_neg = _obs(
        date(2026, 6, 30),
        "0.5",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("100")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("200")),
        ),
        observation_id=21,
    )
    neg = calculate_ratio_input_effects(
        (prev_neg, curr_neg),
        date(2026, 6, 30),
        numerator_role="numerator",
        denominator_role="denominator",
    )
    assert neg.reason is None
    assert neg.numerator_effect == Fraction(-9, 40)
    assert neg.denominator_effect == Fraction(1, 8)
    assert neg.total_change == Fraction(-1, 10)
    assert neg.numerator_effect + neg.denominator_effect == neg.total_change


def test_exact_fraction_sum_for_market_share_and_growth_with_repeating_fractions() -> None:
    # Market share with external denominator institution preserved in lineage.
    share_prev = _obs(
        date(2026, 5, 31),
        "0.100000000000000000",
        (
            DriverInputFact(
                "numerator", "gross_loans", Decimal("1000"), "bbva_mexico", date(2026, 5, 31)
            ),
            DriverInputFact(
                "denominator",
                "gross_loans",
                Decimal("10000"),
                "banca_multiple_total",
                date(2026, 5, 31),
            ),
        ),
        observation_id=30,
    )
    share_curr = _obs(
        date(2026, 6, 30),
        "0.110640000000000000",
        (
            DriverInputFact(
                "numerator", "gross_loans", Decimal("1383"), "bbva_mexico", date(2026, 6, 30)
            ),
            DriverInputFact(
                "denominator",
                "gross_loans",
                Decimal("12500"),
                "banca_multiple_total",
                date(2026, 6, 30),
            ),
        ),
        observation_id=31,
    )
    share = calculate_ratio_input_effects(
        (share_prev, share_curr),
        date(2026, 6, 30),
        numerator_role="numerator",
        denominator_role="denominator",
    )
    assert share.reason is None
    assert share.numerator_effect == Fraction(3447, 100000)
    assert share.denominator_effect == Fraction(-2383, 100000)
    assert share.total_change == Fraction(1064, 100000)
    assert share.numerator_effect + share.denominator_effect == share.total_change
    assert share.current_denominator is not None
    assert share.current_denominator.institution_code == "banca_multiple_total"
    assert share.current_denominator.period_end == date(2026, 6, 30)

    # Growth (N / D - 1) turning negative, with repeating rational effects (11/300 and -14/75).
    growth_prev = _obs(
        date(2026, 5, 31),
        "0.100000000000000000",
        (
            DriverInputFact(
                "current", "gross_loans", Decimal("110"), "bank_a", date(2026, 5, 31)
            ),
            DriverInputFact("base", "gross_loans", Decimal("100"), "bank_a", date(2025, 5, 31)),
        ),
        observation_id=40,
    )
    growth_curr = _obs(
        date(2026, 6, 30),
        "-0.050000000000000000",
        (
            DriverInputFact(
                "current", "gross_loans", Decimal("114"), "bank_a", date(2026, 6, 30)
            ),
            DriverInputFact("base", "gross_loans", Decimal("120"), "bank_a", date(2025, 6, 30)),
        ),
        observation_id=41,
    )
    growth = calculate_ratio_input_effects(
        (growth_prev, growth_curr),
        date(2026, 6, 30),
        numerator_role="current",
        denominator_role="base",
        constant_offset=-1,
    )
    assert growth.reason is None
    assert growth.numerator_effect == Fraction(11, 300)
    assert growth.denominator_effect == Fraction(-14, 75)
    assert growth.total_change == Fraction(-3, 20)
    assert growth.numerator_effect + growth.denominator_effect == growth.total_change
    assert growth.previous_denominator is not None
    assert growth.previous_denominator.period_end == date(2025, 5, 31)
    assert growth.current_denominator is not None
    assert growth.current_denominator.period_end == date(2025, 6, 30)


def test_published_value_agreement_rounds_to_18_decimal_places() -> None:
    prev = _obs(
        date(2026, 5, 31),
        "0.333333333333333333",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("1")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("3")),
        ),
        observation_id=1,
    )
    curr = _obs(
        date(2026, 6, 30),
        "0.666666666666666667",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("2")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("3")),
        ),
        observation_id=2,
    )
    ok = calculate_ratio_input_effects(
        (prev, curr),
        date(2026, 6, 30),
        numerator_role="numerator",
        denominator_role="denominator",
    )
    assert ok.reason is None
    assert ok.numerator_effect == Fraction(1, 3)
    assert ok.denominator_effect == Fraction(0)
    assert ok.total_change == Fraction(1, 3)


def test_every_driver_unavailable_reason() -> None:
    valid_prev = _obs(
        date(2026, 5, 31),
        "0.5",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("100")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("200")),
        ),
        observation_id=1,
    )
    valid_curr = _obs(
        date(2026, 6, 30),
        "0.6",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("150")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("250")),
        ),
        observation_id=2,
    )
    april = _obs(
        date(2026, 4, 30),
        "0.5",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("100")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("200")),
        ),
        observation_id=3,
    )

    def run(
        observations: tuple[DriverObservation, ...],
        *,
        constant_offset: int = 0,
    ) -> str | None:
        res = calculate_ratio_input_effects(
            observations,
            date(2026, 6, 30),
            numerator_role="numerator",
            denominator_role="denominator",
            constant_offset=constant_offset,
        )
        assert res.numerator_effect is None
        assert res.denominator_effect is None
        assert res.total_change is None
        assert res.metric_observation_ids == ()
        return res.reason

    assert run((valid_prev,)) == "missing_current_month"
    assert run((april, valid_curr)) == "missing_previous_month"
    assert (
        run((valid_prev, _obs(date(2026, 6, 30), "0.6", valid_curr.inputs, comparability="PROXY")))
        == "not_comparable"
    )
    assert (
        run((_obs(date(2026, 5, 31), "0.5", valid_prev.inputs, comparability="PROXY"), valid_curr))
        == "not_comparable"
    )
    assert (
        run(
            (
                valid_prev,
                _obs(date(2026, 6, 30), "0.6", valid_curr.inputs, comparability="HARMONIZED"),
            )
        )
        == "not_comparable"
    )
    assert (
        run((valid_prev, _obs(date(2026, 6, 30), "0.6", valid_curr.inputs, version=2)))
        == "mixed_definition_version"
    )
    assert (
        run(
            (
                valid_prev,
                _obs(
                    date(2026, 6, 30),
                    "0.6",
                    (DriverInputFact("numerator", "gross_loans", Decimal("150")),),
                ),
            )
        )
        == "missing_role"
    )
    assert (
        run(
            (
                _obs(
                    date(2026, 5, 31),
                    "0.5",
                    (
                        DriverInputFact("numerator", "gross_loans", Decimal("100")),
                        DriverInputFact("numerator", "gross_loans", Decimal("100")),
                        DriverInputFact("denominator", "traditional_deposits", Decimal("200")),
                    ),
                ),
                valid_curr,
            )
        )
        == "duplicate_role"
    )
    assert (
        run(
            (
                valid_prev,
                _obs(
                    date(2026, 6, 30),
                    "0.6",
                    (
                        DriverInputFact("numerator", "gross_loans", Decimal("150")),
                        DriverInputFact("denominator", "traditional_deposits", Decimal("0")),
                    ),
                ),
            )
        )
        == "denominator_not_positive"
    )
    assert (
        run(
            (
                _obs(
                    date(2026, 5, 31),
                    "0.5",
                    (
                        DriverInputFact("numerator", "gross_loans", Decimal("100")),
                        DriverInputFact("denominator", "traditional_deposits", Decimal("-200")),
                    ),
                ),
                valid_curr,
            )
        )
        == "denominator_not_positive"
    )
    assert (
        run((valid_prev, _obs(date(2026, 6, 30), "0.600000000000000001", valid_curr.inputs)))
        == "value_input_mismatch"
    )
    assert run((valid_prev, valid_curr), constant_offset=-1) == "value_input_mismatch"


def test_driver_input_order_does_not_matter() -> None:
    prev = _obs(
        date(2026, 5, 31),
        "0.5",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("100")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("200")),
        ),
        observation_id=10,
    )
    curr = _obs(
        date(2026, 6, 30),
        "0.6",
        (
            DriverInputFact("denominator", "traditional_deposits", Decimal("250")),
            DriverInputFact("numerator", "gross_loans", Decimal("150")),
        ),
        observation_id=11,
    )
    earlier = _obs(
        date(2026, 4, 30),
        "0.4",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("80")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("200")),
        ),
        observation_id=9,
    )

    expected = calculate_ratio_input_effects(
        (earlier, prev, curr),
        date(2026, 6, 30),
        numerator_role="numerator",
        denominator_role="denominator",
    )
    reversed_result = calculate_ratio_input_effects(
        (curr, prev, earlier),
        date(2026, 6, 30),
        numerator_role="numerator",
        denominator_role="denominator",
    )
    assert reversed_result == expected


def test_driver_validation_guards_reject_malformed_inputs() -> None:
    with pytest.raises(ValueError, match="calendar month end"):
        previous_month_end(date(2026, 6, 15))
    with pytest.raises(ValueError, match="finite Decimal"):
        DriverInputFact("numerator", "gross_loans", 1.5)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="finite Decimal"):
        DriverInputFact("numerator", "gross_loans", Decimal("NaN"))
    with pytest.raises(ValueError, match="calendar month end"):
        DriverInputFact("numerator", "gross_loans", Decimal("1"), period_end=date(2026, 6, 15))

    obs = _obs(
        date(2026, 6, 30),
        "0.5",
        (
            DriverInputFact("numerator", "gross_loans", Decimal("1")),
            DriverInputFact("denominator", "traditional_deposits", Decimal("2")),
        ),
    )
    with pytest.raises(ValueError, match="duplicate period_end"):
        calculate_ratio_input_effects(
            (obs, obs),
            date(2026, 6, 30),
            numerator_role="numerator",
            denominator_role="denominator",
        )
    with pytest.raises(ValueError, match="must be different"):
        calculate_ratio_input_effects(
            (obs,),
            date(2026, 6, 30),
            numerator_role="numerator",
            denominator_role="numerator",
        )
    with pytest.raises(ValueError, match="exclude PROXY"):
        calculate_ratio_input_effects(
            (obs,),
            date(2026, 6, 30),
            numerator_role="numerator",
            denominator_role="denominator",
            allowed_comparabilities={"EXACT", "PROXY"},
        )
    with pytest.raises(ValueError, match="constant_offset"):
        calculate_ratio_input_effects(
            (obs,),
            date(2026, 6, 30),
            numerator_role="numerator",
            denominator_role="denominator",
            constant_offset=True,
        )


def test_changed_drivers_need_a_new_definition_version() -> None:
    document = load_analytics_document(Path("config/analytics.yml"))
    reviewed = {
        (item.code, item.definition_version): analytics_definition_hash(item)
        for item in document.drivers
    }
    assert reviewed == {
        ("ratio_input_effects", 1): (
            "69f51fcb71d8598cc4ba570d4eb53d88e86eab5c37fb5260b46393a9b71c559d"
        ),
    }
    assert sha256(inspect.getsource(drivers_module).encode()).hexdigest() == (
        "f4c615d7440873fbef033218e686e5d9a72917d1334fbd69e4c2b70fbc1bd9a3"
    )
