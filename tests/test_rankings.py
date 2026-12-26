"""Unit tests for pure comparable monthly bank ranking calculations (ADR 0020)."""

from __future__ import annotations

import ast
import inspect
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest

from mx_bank_monitor.config.loader import load_analytics_document
from mx_bank_monitor.config.models import analytics_definition_hash
from mx_bank_monitor.domain import rankings
from mx_bank_monitor.domain.rankings import (
    RankingEntry,
    RankingObservation,
    calculate_comparable_ranking,
)


def _obs(
    institution_code: str,
    value: str | None,
    *,
    comparability: str = "EXACT",
    scope: str = "individual_legal_entity",
    version: int = 1,
    observation_id: int = 1,
) -> RankingObservation:
    if value is None:
        return RankingObservation(institution_code=institution_code)
    return RankingObservation(
        institution_code=institution_code,
        metric_value=Decimal(value),
        comparability=comparability,
        reporting_scope_code=scope,
        metric_definition_version=version,
        metric_observation_id=observation_id,
    )


def test_rankings_module_has_no_pydantic_db_or_dashboard_imports() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "mx_bank_monitor"
        / "domain"
        / "rankings.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    forbidden = ("pydantic", "psycopg", "streamlit", "plotly", "mx_bank_monitor.dashboard")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith(forbidden)


def test_descending_order_and_competition_ties_skip_next_position() -> None:
    observations = (
        _obs("bank_b", "0.70", observation_id=102),
        _obs("bank_c", "0.80", observation_id=103),
        _obs("bank_a", "0.80", observation_id=101),
        _obs("bank_d", "0.95", observation_id=104),
    )

    result = calculate_comparable_ranking(observations)

    assert result.reason is None
    assert result.banks_participating == 4
    assert result.banks_covered == 4
    assert result.excluded_comparability_banks == ()
    assert result.missing_value_banks == ()
    assert result.reporting_scope_code == "individual_legal_entity"
    assert result.metric_definition_version == 1
    assert result.entries == (
        RankingEntry(1, "bank_d", Decimal("0.95"), 104),
        RankingEntry(2, "bank_a", Decimal("0.80"), 101),
        RankingEntry(2, "bank_c", Decimal("0.80"), 103),
        RankingEntry(4, "bank_b", Decimal("0.70"), 102),
    )
    assert result.metric_observation_ids == (104, 101, 103, 102)

    three_way = calculate_comparable_ranking(
        (
            _obs("bank_z", "0.50", observation_id=1),
            _obs("bank_a", "0.50", observation_id=2),
            _obs("bank_m", "0.50", observation_id=3),
            _obs("bank_low", "0.40", observation_id=4),
        )
    )
    assert [(entry.position, entry.institution_code) for entry in three_way.entries] == [
        (1, "bank_a"),
        (1, "bank_m"),
        (1, "bank_z"),
        (4, "bank_low"),
    ]


def test_input_order_does_not_matter() -> None:
    ordered = (
        _obs("bank_a", "0.90", observation_id=1),
        _obs("bank_b", "0.80", observation_id=2),
        _obs("bank_c", "0.80", observation_id=3),
        _obs("bank_d", "0.99", comparability="PROXY", observation_id=4),
        _obs("bank_e", None),
    )
    reversed_input = tuple(reversed(ordered))
    shuffled_input = ordered[::2] + ordered[1::2]

    expected = calculate_comparable_ranking(ordered)
    assert calculate_comparable_ranking(reversed_input) == expected
    assert calculate_comparable_ranking(shuffled_input) == expected


def test_proxy_and_non_allowed_comparability_are_excluded_and_listed() -> None:
    observations = (
        _obs("bank_a", "0.91", observation_id=1),
        _obs("bank_b", "0.82", observation_id=2),
        _obs("bank_proxy", "1.20", comparability="PROXY", observation_id=3),
        _obs("bank_harm", "0.95", comparability="HARMONIZED", observation_id=4),
    )

    result = calculate_comparable_ranking(observations)

    assert result.reason is None
    assert result.banks_participating == 2
    assert result.banks_covered == 4
    assert result.excluded_comparability_banks == ("bank_harm", "bank_proxy")
    assert result.missing_value_banks == ()
    assert [(entry.position, entry.institution_code) for entry in result.entries] == [
        (1, "bank_a"),
        (2, "bank_b"),
    ]
    assert result.metric_observation_ids == (1, 2)


def test_missing_bank_is_listed_and_counted_in_covered() -> None:
    observations = (
        _obs("bank_a", "0.91", observation_id=1),
        _obs("bank_b", "0.82", observation_id=2),
        _obs("bank_missing", None),
    )

    result = calculate_comparable_ranking(observations)

    assert result.reason is None
    assert result.banks_participating == 2
    assert result.banks_covered == 3
    assert result.excluded_comparability_banks == ()
    assert result.missing_value_banks == ("bank_missing",)
    assert [entry.institution_code for entry in result.entries] == ["bank_a", "bank_b"]


def test_one_comparable_bank_gives_no_ranking() -> None:
    observations = (
        _obs("bank_exact", "0.91", observation_id=1),
        _obs("bank_proxy", "0.95", comparability="PROXY", observation_id=2),
        _obs("bank_harm", "0.88", comparability="HARMONIZED", observation_id=3),
        _obs("bank_missing", None),
    )

    result = calculate_comparable_ranking(observations)

    assert result.entries == ()
    assert result.reason == "not_enough_banks"
    assert result.banks_participating == 1
    assert result.banks_covered == 4
    assert result.excluded_comparability_banks == ("bank_harm", "bank_proxy")
    assert result.missing_value_banks == ("bank_missing",)
    assert result.reporting_scope_code == "individual_legal_entity"
    assert result.metric_definition_version == 1
    assert result.metric_observation_ids == ()

    empty_result = calculate_comparable_ranking((_obs("bank_missing", None),))
    assert empty_result.entries == ()
    assert empty_result.reason == "not_enough_banks"
    assert empty_result.banks_participating == 0
    assert empty_result.banks_covered == 1
    assert empty_result.reporting_scope_code is None
    assert empty_result.metric_definition_version is None


def test_mixed_scope_blocks_ranking_without_silent_choice() -> None:
    observations = (
        _obs("bank_a", "0.91", scope="individual_legal_entity", observation_id=1),
        _obs("bank_b", "0.82", scope="bank_with_sofom_er", observation_id=2),
        _obs("bank_missing", None),
    )

    result = calculate_comparable_ranking(observations)

    assert result.entries == ()
    assert result.reason == "mixed_scope"
    assert result.banks_participating == 2
    assert result.banks_covered == 3
    assert result.missing_value_banks == ("bank_missing",)
    assert result.reporting_scope_code is None
    assert result.metric_definition_version is None
    assert result.metric_observation_ids == ()

    # An excluded PROXY bank with another scope does not contaminate participating banks.
    unaffected = calculate_comparable_ranking(
        (
            _obs("bank_a", "0.91", scope="individual_legal_entity", observation_id=1),
            _obs("bank_b", "0.82", scope="individual_legal_entity", observation_id=2),
            _obs(
                "bank_proxy",
                "0.99",
                comparability="PROXY",
                scope="bank_with_sofom_er",
                observation_id=3,
            ),
        )
    )
    assert unaffected.reason is None
    assert len(unaffected.entries) == 2
    assert unaffected.excluded_comparability_banks == ("bank_proxy",)


def test_mixed_definition_version_blocks_ranking_without_silent_choice() -> None:
    observations = (
        _obs("bank_a", "0.91", version=1, observation_id=1),
        _obs("bank_b", "0.82", version=2, observation_id=2),
    )

    result = calculate_comparable_ranking(observations)

    assert result.entries == ()
    assert result.reason == "mixed_definition_version"
    assert result.banks_participating == 2
    assert result.banks_covered == 2
    assert result.reporting_scope_code == "individual_legal_entity"
    assert result.metric_definition_version is None
    assert result.metric_observation_ids == ()

    # An excluded PROXY bank with another version does not contaminate participating banks.
    unaffected = calculate_comparable_ranking(
        (
            _obs("bank_a", "0.91", version=2, observation_id=1),
            _obs("bank_b", "0.82", version=2, observation_id=2),
            _obs("bank_proxy", "0.99", comparability="PROXY", version=1, observation_id=3),
        )
    )
    assert unaffected.reason is None
    assert unaffected.metric_definition_version == 2


def test_negative_growth_values_are_ordered_highest_first() -> None:
    observations = (
        _obs("bank_d", "-0.0523", observation_id=4),
        _obs("bank_b", "-0.0100", observation_id=2),
        _obs("bank_c", "-0.0523", observation_id=3),
        _obs("bank_a", "0.0250", observation_id=1),
    )

    result = calculate_comparable_ranking(observations)

    assert result.reason is None
    assert [(e.position, e.institution_code, e.metric_value) for e in result.entries] == [
        (1, "bank_a", Decimal("0.0250")),
        (2, "bank_b", Decimal("-0.0100")),
        (3, "bank_c", Decimal("-0.0523")),
        (3, "bank_d", Decimal("-0.0523")),
    ]


def test_values_differing_only_after_shown_decimals_do_not_tie() -> None:
    # Both format to 10.00% at 2 decimal places, and also test >28 digits precision.
    observations = (
        _obs("bank_b", "0.100030000000000000", observation_id=2),
        _obs("bank_a", "0.100040000000000000", observation_id=1),
        _obs("bank_c", "0.1000300000000000000000000000001", observation_id=3),
    )

    result = calculate_comparable_ranking(observations)

    assert result.reason is None
    assert [(entry.position, entry.institution_code) for entry in result.entries] == [
        (1, "bank_a"),
        (2, "bank_c"),
        (3, "bank_b"),
    ]


def test_validation_guards_reject_malformed_inputs() -> None:
    with pytest.raises(ValueError, match="institution_code"):
        RankingObservation("")
    with pytest.raises(ValueError, match="observation metadata"):
        RankingObservation("bank_a", None, comparability="EXACT")
    with pytest.raises(ValueError, match="finite Decimal"):
        RankingObservation(
            "bank_a",
            1.5,  # type: ignore[arg-type]
            "EXACT",
            "individual_legal_entity",
            1,
            1,
        )
    with pytest.raises(ValueError, match="finite Decimal"):
        RankingObservation("bank_a", Decimal("NaN"), "EXACT", "individual_legal_entity", 1, 1)
    with pytest.raises(ValueError, match="comparability"):
        RankingObservation("bank_a", Decimal("1"), None, "individual_legal_entity", 1, 1)
    with pytest.raises(ValueError, match="reporting_scope_code"):
        RankingObservation("bank_a", Decimal("1"), "EXACT", None, 1, 1)
    with pytest.raises(ValueError, match="metric_definition_version"):
        RankingObservation("bank_a", Decimal("1"), "EXACT", "individual_legal_entity", 0, 1)
    with pytest.raises(ValueError, match="metric_observation_id"):
        RankingObservation("bank_a", Decimal("1"), "EXACT", "individual_legal_entity", 1, 0)

    first = _obs("bank_a", "0.90", observation_id=1)
    second = _obs("bank_b", "0.80", observation_id=2)
    with pytest.raises(ValueError, match="duplicate institution_code"):
        calculate_comparable_ranking((first, first))
    with pytest.raises(ValueError, match="greater than or equal to 2"):
        calculate_comparable_ranking((first, second), minimum_banks=1)
    with pytest.raises(ValueError, match="exclude PROXY"):
        calculate_comparable_ranking(
            (first, second), allowed_comparabilities={"EXACT", "PROXY"}
        )
    with pytest.raises(ValueError, match="exclude PROXY"):
        calculate_comparable_ranking(
            (first, second), allowed_comparabilities={"NOT_COMPARABLE"}
        )


def test_a_changed_ranking_needs_a_new_definition_version() -> None:
    document = load_analytics_document(Path("config/analytics.yml"))
    reviewed = {
        (item.code, item.definition_version): analytics_definition_hash(item)
        for item in document.rankings
    }
    assert reviewed == {
        ("comparable_bank_ranking", 1): (
            "e720e7edb3ec8bd4fa5b13341882aab758c25cbf0e0be59cf36b8ac8bd999a52"
        )
    }
    assert sha256(inspect.getsource(rankings).encode()).hexdigest() == (
        "eb82d5545574e9a7166c9a2f0641e07df36047c222ba96328568af253f1f656e"
    )
