"""Unit, configuration, window, and database tests for the CNBV delinquency ratio (IMOR)."""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction
from itertools import product
from pathlib import Path

import pytest
from test_metric_engine import (
    _backfill_periods,
    _calculate,
    _canonical_fact_id,
    _metric_by_code,
)
from test_regulatory_slice import CONFIG_DIR, _rows, _scalar

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.dashboard.data import (
    display_concept_label,
    display_metric_label,
    format_alert_metric_phrase_es,
)
from mx_bank_monitor.domain.metric_engine import (
    METRIC_IMPLEMENTATIONS,
    MetricUndefinedError,
    round_half_even,
)
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_period_window import (
    WINDOW_CONCEPTS,
    expected_combinations,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import REQUIRED_SALDO_CODES


def test_delinquency_ratio_roles_and_exact_repeating_fraction() -> None:
    implementation = METRIC_IMPLEMENTATIONS["delinquency_ratio"]
    assert implementation.roles == frozenset({"stage_3", "stages_1_2"})

    calc = implementation.calculate
    one_third = calc({"stage_3": Decimal("100.00"), "stages_1_2": Decimal("200.00")})
    assert one_third == Fraction(1, 3)
    assert round_half_even(one_third, 18) == Decimal("0.333333333333333333")

    two_thirds = calc({"stage_3": Decimal("2"), "stages_1_2": Decimal("1")})
    assert two_thirds == Fraction(2, 3)
    assert round_half_even(two_thirds, 18) == Decimal("0.666666666666666667")

    assert calc({"stage_3": Decimal("0"), "stages_1_2": Decimal("500.50")}) == Fraction(0)
    assert calc({"stage_3": Decimal("500.50"), "stages_1_2": Decimal("0")}) == Fraction(1)


@pytest.mark.parametrize(
    ("stage_3", "stages_1_2", "reason"),
    [
        ("0", "0", "denominator_not_positive"),
        ("-0.01", "100", "numerator_negative"),
        ("-10", "5", "numerator_negative"),
        ("-10", "-5", "numerator_negative"),
        ("100", "-0.01", "stages_1_2_negative"),
        ("10", "-10", "stages_1_2_negative"),
        ("5", "-10", "stages_1_2_negative"),
    ],
)
def test_delinquency_ratio_rejects_zero_loans_and_negative_inputs(
    stage_3: str, stages_1_2: str, reason: str
) -> None:
    calc = METRIC_IMPLEMENTATIONS["delinquency_ratio"].calculate
    with pytest.raises(MetricUndefinedError, match=reason):
        calc({"stage_3": Decimal(stage_3), "stages_1_2": Decimal(stages_1_2)})


def test_delinquency_ratio_yaml_definition_matches_implementation() -> None:
    bundle = load_config_bundle(CONFIG_DIR)
    metric = next(item for item in bundle.metrics.metrics if item.code == "delinquency_ratio")
    implementation = METRIC_IMPLEMENTATIONS[metric.implementation_key or ""]

    assert metric.definition_version == 1
    assert metric.label == "Delinquency ratio"
    assert metric.lifecycle.value == "active"
    assert metric.implementation_key == "delinquency_ratio"
    assert metric.reporting_scope_rule.value == "exact"
    assert metric.frequency.value == "monthly"
    assert (
        metric.output.unit_code,
        metric.output.display_format.value,
        metric.output.display_decimal_places,
    ) == ("ratio", "percent", 2)
    assert (
        metric.rounding.mode.value,
        metric.rounding.calculation_decimal_places,
    ) == ("ROUND_HALF_EVEN", 18)
    assert {item.role for item in metric.inputs} == implementation.roles
    assert {
        (
            item.role,
            item.canonical_concept_code,
            item.reporting_scope_code,
            item.institution_code,
            item.period_offset_months,
        )
        for item in metric.inputs
    } == {
        ("stage_3", "loans_stage_3", "individual_legal_entity", None, 0),
        ("stages_1_2", "loans_stages_1_2", "individual_legal_entity", None, 0),
    }
    lowered = metric.methodology_description.lower()
    assert "stage 3" in lowered
    assert "stage 1 and 2" in lowered
    assert "fair value" in lowered
    assert "imor" in lowered
    assert display_metric_label("delinquency_ratio", "Fallback") == "Índice de morosidad (IMOR)"
    assert (
        format_alert_metric_phrase_es("delinquency_ratio", "Fallback")
        == "el índice de morosidad"
    )
    assert [display_concept_label(item.canonical_concept_code) for item in metric.inputs] == [
        "Cartera en etapa 3",
        "Cartera en etapas 1 y 2",
    ]


def test_expected_combinations_for_040124_in_202207_and_202208() -> None:
    citi_202207 = [
        combo for combo in expected_combinations("202207") if combo[0] == "040124"
    ]
    assert citi_202207 == [
        ("040124", concept, saldo)
        for concept in ("40100001", "40100002", "40100013")
        for saldo in ("130", "133")
    ]

    citi_202208 = [
        combo for combo in expected_combinations("202208") if combo[0] == "040124"
    ]
    assert len(WINDOW_CONCEPTS) == 7
    assert citi_202208 == sorted(
        ("040124", concept, saldo)
        for concept, saldo in product(WINDOW_CONCEPTS, REQUIRED_SALDO_CODES)
    )
    assert len(citi_202208) == 14


@pytest.mark.usefixtures("first_reviewed_banks")
def test_delinquency_ratio_loads_calculates_and_stores_value_with_lineage(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    overrides = {
        ("202606", "040012", "40100341", "130"): "1000.0",
        ("202606", "040012", "40100224", "130"): "2000.0",
    }
    _backfill_periods(
        migrated_database_url,
        LocalArtifactStore(tmp_path),
        ("202606",),
        later_period="202607",
        overrides=overrides,
    )

    report = _calculate(migrated_database_url, _metric_by_code("delinquency_ratio"))
    assert (report.status, report.created, report.reused, report.skipped) == (
        "succeeded",
        4,
        0,
        (),
    )

    stored_value = _scalar(
        migrated_database_url,
        "select o.metric_value from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "join registry.institutions i using (institution_id) "
        "where d.metric_code = 'delinquency_ratio' "
        "and i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30'",
    )
    assert stored_value == Decimal("0.333333333333333333")

    stage_3_fact = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "loans_stage_3", "2026-06-30"
    )
    stages_1_2_fact = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "loans_stages_1_2", "2026-06-30"
    )
    lineage = _rows(
        migrated_database_url,
        "select inp.input_role, inp.reported_fact_id, f.parsed_value "
        "from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "join registry.institutions i using (institution_id) "
        "join metrics.metric_observation_inputs inp using (metric_observation_id) "
        "join reported.reported_facts f using (reported_fact_id) "
        "where d.metric_code = 'delinquency_ratio' "
        "and i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30' "
        "order by inp.input_role",
    )
    assert lineage == [
        ("stage_3", stage_3_fact, Decimal("1000.0")),
        ("stages_1_2", stages_1_2_fact, Decimal("2000.0")),
    ]
