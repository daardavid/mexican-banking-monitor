"""Unit tests for pure deterministic alert evaluation (ADR 0021)."""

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
from mx_bank_monitor.config.models import analytics_definition_hash
from mx_bank_monitor.domain import alerts as alerts_module
from mx_bank_monitor.domain.alerts import (
    AlertObservation,
    LargestChangeFacts,
    LargestChangeRule,
    MissingValueFacts,
    MissingValueRule,
    PercentileExtremeFacts,
    PercentileExtremeRule,
    evaluate_alerts,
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
    metric_code: str = "loans_to_deposits",
    institution_code: str = "bank_a",
    start: tuple[int, int] = (2025, 5),
    comparabilities: dict[int, str] | None = None,
    versions: dict[int, int] | None = None,
    skip_indices: set[int] | None = None,
    id_base: int = 100,
) -> tuple[AlertObservation, ...]:
    comp_map = comparabilities or {}
    ver_map = versions or {}
    skipped = skip_indices or set()
    months = _month_ends(start[0], start[1], len(values))
    items: list[AlertObservation] = []
    for index, (month_end, raw) in enumerate(zip(months, values, strict=True)):
        if index in skipped:
            continue
        items.append(
            AlertObservation(
                metric_code=metric_code,
                institution_code=institution_code,
                period_end=month_end,
                metric_value=Decimal(raw),
                comparability=comp_map.get(index, "EXACT"),
                metric_definition_version=ver_map.get(index, 1),
                metric_observation_id=id_base + index,
            )
        )
    return tuple(items)


def _percentile_rule(metrics: tuple[str, ...] = ("loans_to_deposits",)) -> PercentileExtremeRule:
    return PercentileExtremeRule(
        code="historical_extreme",
        definition_version=1,
        metric_codes=metrics,
        allowed_comparabilities=frozenset({"EXACT"}),
        window_months=36,
        minimum_observations=13,
        low=Decimal("5"),
        high=Decimal("95"),
    )


def _largest_change_rule(metrics: tuple[str, ...] = ("loans_to_deposits",)) -> LargestChangeRule:
    return LargestChangeRule(
        code="largest_monthly_change",
        definition_version=1,
        metric_codes=metrics,
        allowed_comparabilities=frozenset({"EXACT"}),
        window_months=36,
        minimum_changes=12,
    )


def _missing_rule(metrics: tuple[str, ...] = ("loans_to_deposits",)) -> MissingValueRule:
    return MissingValueRule(
        code="missing_value",
        definition_version=1,
        metric_codes=metrics,
        allowed_comparabilities=frozenset({"EXACT"}),
    )


def test_alerts_module_has_no_pydantic_db_or_dashboard_imports() -> None:
    path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "mx_bank_monitor"
        / "domain"
        / "alerts.py"
    )
    tree = ast.parse(path.read_text(encoding="utf-8"))
    forbidden = ("pydantic", "psycopg", "streamlit", "plotly", "mx_bank_monitor.dashboard")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith(forbidden)
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            assert not node.module.startswith(forbidden)


def test_percentile_extreme_fires_and_does_not_fire_at_exact_limits() -> None:
    rule = _percentile_rule()

    # 30 distinct values: 2nd smallest -> (1 + 0.5) / 30 * 100 = 5.0 (fires at low == 5).
    low_at_limit = _series(
        [*[str(i) for i in range(0, 30) if i != 1], "1"],
        start=(2024, 1),
    )
    res_low = evaluate_alerts(low_at_limit, date(2026, 6, 30), (rule,))
    assert res_low.evaluated_checks == 1
    assert res_low.not_evaluated == ()
    assert len(res_low.alerts) == 1
    assert res_low.alerts[0].facts == PercentileExtremeFacts(
        percentile=Decimal("5.0"),
        observations_used=30,
        window_months=36,
        low=Decimal("5"),
        high=Decimal("95"),
        side="low",
    )
    assert res_low.alerts[0].metric_observation_ids == tuple(range(100, 130))

    # 29 distinct values: 2nd smallest -> 1.5 / 29 * 100 = 5.2 (> 5, does not fire).
    low_just_above = _series(
        [*[str(i) for i in range(0, 29) if i != 1], "1"],
        start=(2024, 2),
    )
    res_above = evaluate_alerts(low_just_above, date(2026, 6, 30), (rule,))
    assert res_above.evaluated_checks == 1
    assert res_above.alerts == ()

    # 30 distinct values: 2nd largest -> (28 + 0.5) / 30 * 100 = 95.0 (fires at high == 95).
    high_at_limit = _series(
        [*[str(i) for i in range(0, 30) if i != 28], "28"],
        start=(2024, 1),
    )
    res_high = evaluate_alerts(high_at_limit, date(2026, 6, 30), (rule,))
    assert len(res_high.alerts) == 1
    assert res_high.alerts[0].facts == PercentileExtremeFacts(
        percentile=Decimal("95.0"),
        observations_used=30,
        window_months=36,
        low=Decimal("5"),
        high=Decimal("95"),
        side="high",
    )

    # 29 distinct values: 2nd largest -> 27.5 / 29 * 100 = 94.8 (< 95, does not fire).
    high_just_below = _series(
        [*[str(i) for i in range(0, 29) if i != 27], "27"],
        start=(2024, 2),
    )
    res_below = evaluate_alerts(high_just_below, date(2026, 6, 30), (rule,))
    assert res_below.evaluated_checks == 1
    assert res_below.alerts == ()


def test_percentile_extreme_short_history_proxy_version_and_gap() -> None:
    rule = _percentile_rule()

    short = _series([str(i) for i in range(1, 13)], start=(2025, 7))
    res_short = evaluate_alerts(short, date(2026, 6, 30), (rule,))
    assert res_short.alerts == ()
    assert res_short.evaluated_checks == 0
    assert [(c.institution_code, c.reason) for c in res_short.not_evaluated] == [
        ("bank_a", "not_enough_history")
    ]

    proxy_curr = _series(
        [str(i) for i in range(1, 15)],
        start=(2025, 5),
        comparabilities={13: "PROXY"},
    )
    res_proxy = evaluate_alerts(proxy_curr, date(2026, 6, 30), (rule,))
    assert res_proxy.alerts == ()
    assert [(c.institution_code, c.reason) for c in res_proxy.not_evaluated] == [
        ("bank_a", "not_comparable")
    ]

    # 13 months where 1 earlier month is v1 and target is v2 -> only 12 v2 months -> short.
    version_change = _series(
        [str(i) for i in range(1, 14)],
        start=(2025, 6),
        versions={0: 1, **{i: 2 for i in range(1, 13)}},
    )
    res_ver = evaluate_alerts(version_change, date(2026, 6, 30), (rule,))
    assert res_ver.alerts == ()
    assert res_ver.not_evaluated[0].reason == "not_enough_history"


def test_largest_change_fires_limits_tie_and_negative_change() -> None:
    rule = _largest_change_rule()

    # 14 consecutive months (May 2025..Jun 2026) -> 12 earlier changes of +0.01, current +0.02.
    base_vals = [*[f"0.{10 + i:02d}" for i in range(13)], "0.24"]
    obs_fire = _series(base_vals, start=(2025, 5))
    res_fire = evaluate_alerts(obs_fire, date(2026, 6, 30), (rule,))
    assert res_fire.evaluated_checks == 1
    assert res_fire.not_evaluated == ()
    assert len(res_fire.alerts) == 1
    assert res_fire.alerts[0].facts == LargestChangeFacts(
        change=Decimal("0.02"),
        previous_period=date(2026, 5, 31),
        largest_earlier_change=Decimal("0.01"),
        largest_earlier_change_period=date(2026, 5, 31),
        earlier_changes_count=12,
        window_months=36,
    )
    assert res_fire.alerts[0].metric_observation_ids == tuple(range(100, 114))

    # Negative current change of -0.03 beats earlier +0.02.
    neg_vals = [*[f"0.{10 + i:02d}" for i in range(12)], "0.23", "0.20"]
    obs_neg = _series(neg_vals, start=(2025, 5))
    res_neg = evaluate_alerts(obs_neg, date(2026, 6, 30), (rule,))
    assert len(res_neg.alerts) == 1
    assert res_neg.alerts[0].facts == LargestChangeFacts(
        change=Decimal("-0.03"),
        previous_period=date(2026, 5, 31),
        largest_earlier_change=Decimal("0.02"),
        largest_earlier_change_period=date(2026, 5, 31),
        earlier_changes_count=12,
        window_months=36,
    )

    # Exact tie (both same sign +0.01 and opposite sign -0.01) does NOT fire.
    tie_same = _series([f"0.{10 + i:02d}" for i in range(14)], start=(2025, 5))
    res_tie_same = evaluate_alerts(tie_same, date(2026, 6, 30), (rule,))
    assert res_tie_same.evaluated_checks == 1
    assert res_tie_same.alerts == ()

    tie_opp = _series([*[f"0.{10 + i:02d}" for i in range(13)], "0.21"], start=(2025, 5))
    res_tie_opp = evaluate_alerts(tie_opp, date(2026, 6, 30), (rule,))
    assert res_tie_opp.evaluated_checks == 1
    assert res_tie_opp.alerts == ()

    # Short history: 13 months -> only 11 earlier changes (< minimum_changes=12).
    short = _series([*[f"0.{10 + i:02d}" for i in range(12)], "0.90"], start=(2025, 6))
    res_short = evaluate_alerts(short, date(2026, 6, 30), (rule,))
    assert res_short.alerts == ()
    assert res_short.evaluated_checks == 0
    assert res_short.not_evaluated[0].reason == "not_enough_history"


@pytest.mark.parametrize(("months", "alerts"), [(37, 1), (36, 0)])
def test_largest_change_uses_only_changes_inside_the_window(months: int, alerts: int) -> None:
    # The first change is the largest. With 37 months its start is one month before the window.
    values = ["10", *["20"] * (months - 2), "25"]
    observations = _series(values)
    result = evaluate_alerts(
        observations,
        observations[-1].period_end,
        (_largest_change_rule(),),
        covered_institutions=("bank_a",),
    )
    assert len(result.alerts) == alerts
    if alerts:
        facts = result.alerts[0].facts
        assert isinstance(facts, LargestChangeFacts)
        assert facts.earlier_changes_count == 34


def test_largest_change_gap_proxy_and_version_change() -> None:
    rule = _largest_change_rule()

    # Gap inside window: Apr 2025..Jun 2026 (15 months) with index 5 missing.
    # Dropping index 5 removes two consecutive pairs -> 11 earlier changes -> not_enough_history!
    # Also jump across the gap is huge (0.14 -> 0.50), proving the gap never becomes a change.
    vals_gap = [
        "0.10",
        "0.11",
        "0.12",
        "0.13",
        "0.14",
        "0.15",  # skipped
        "0.50",
        "0.51",
        "0.52",
        "0.53",
        "0.54",
        "0.55",
        "0.56",
        "0.57",
        "0.60",
    ]
    obs_gap_short = _series(vals_gap, start=(2025, 4), skip_indices={5})
    res_gap_short = evaluate_alerts(obs_gap_short, date(2026, 6, 30), (rule,))
    assert res_gap_short.alerts == ()
    assert res_gap_short.not_evaluated[0].reason == "not_enough_history"

    # Add 1 more earlier month (16 months, 1 gap -> 12 earlier changes); jump across gap is
    # ignored so current +0.03 beats all real consecutive changes (+0.01).
    obs_gap_enough = _series(["0.09", *vals_gap], start=(2025, 3), skip_indices={6})
    res_gap_enough = evaluate_alerts(obs_gap_enough, date(2026, 6, 30), (rule,))
    assert len(res_gap_enough.alerts) == 1
    facts = res_gap_enough.alerts[0].facts
    assert isinstance(facts, LargestChangeFacts)
    assert facts.change == Decimal("0.03")
    assert facts.largest_earlier_change == Decimal("0.01")
    assert facts.earlier_changes_count == 12

    # Missing immediately previous month -> missing_previous_month.
    obs_no_prev = _series(
        [f"0.{10 + i:02d}" for i in range(15)],
        start=(2025, 4),
        skip_indices={13},
    )
    res_no_prev = evaluate_alerts(obs_no_prev, date(2026, 6, 30), (rule,))
    assert res_no_prev.alerts == ()
    assert res_no_prev.not_evaluated[0].reason == "missing_previous_month"

    # PROXY in current or previous month -> not_comparable.
    obs_proxy_curr = _series(
        [f"0.{10 + i:02d}" for i in range(14)],
        start=(2025, 5),
        comparabilities={13: "PROXY"},
    )
    assert (
        evaluate_alerts(obs_proxy_curr, date(2026, 6, 30), (rule,)).not_evaluated[0].reason
        == "not_comparable"
    )
    obs_proxy_prev = _series(
        [f"0.{10 + i:02d}" for i in range(14)],
        start=(2025, 5),
        comparabilities={12: "PROXY"},
    )
    assert (
        evaluate_alerts(obs_proxy_prev, date(2026, 6, 30), (rule,)).not_evaluated[0].reason
        == "not_comparable"
    )

    # PROXY in an earlier month drops both adjacent changes -> 10 earlier changes -> short history.
    obs_proxy_mid = _series(
        [*[f"0.{10 + i:02d}" for i in range(13)], "0.99"],
        start=(2025, 5),
        comparabilities={5: "PROXY"},
    )
    assert (
        evaluate_alerts(obs_proxy_mid, date(2026, 6, 30), (rule,)).not_evaluated[0].reason
        == "not_enough_history"
    )

    # Version change between previous and current -> mixed_definition_version.
    obs_ver_diff = _series(
        [f"0.{10 + i:02d}" for i in range(14)],
        start=(2025, 5),
        versions={13: 2},
    )
    assert (
        evaluate_alerts(obs_ver_diff, date(2026, 6, 30), (rule,)).not_evaluated[0].reason
        == "mixed_definition_version"
    )

    # Earlier months with v1 excluded when current pair is v2.
    obs_old_ver = _series(
        ["0.01", "0.99", *[f"0.{10 + i:02d}" for i in range(13)], "0.50"],
        start=(2025, 3),
        versions={0: 1, 1: 1, **{i: 2 for i in range(2, 16)}},
    )
    res_old_ver = evaluate_alerts(obs_old_ver, date(2026, 6, 30), (rule,))
    assert len(res_old_ver.alerts) == 1
    ver_facts = res_old_ver.alerts[0].facts
    assert isinstance(ver_facts, LargestChangeFacts)
    assert ver_facts.earlier_changes_count == 12
    assert ver_facts.largest_earlier_change == Decimal("0.01")


def test_missing_value_rule_normal_all_missing_and_proxy() -> None:
    rule = _missing_rule()
    observations = (
        AlertObservation(
            "loans_to_deposits", "bank_a", date(2026, 5, 31), Decimal("0.8"), "EXACT", 1, 1
        ),
        AlertObservation(
            "loans_to_deposits", "bank_a", date(2026, 6, 30), Decimal("0.8"), "EXACT", 1, 2
        ),
        AlertObservation(
            "loans_to_deposits", "bank_b", date(2026, 5, 31), Decimal("0.7"), "EXACT", 1, 3
        ),
    )

    res = evaluate_alerts(observations, date(2026, 6, 30), (rule,))
    assert res.evaluated_checks == 2
    assert res.not_evaluated == ()
    assert len(res.alerts) == 1
    assert res.alerts[0].institution_code == "bank_b"
    assert res.alerts[0].facts == MissingValueFacts(last_period_end=date(2026, 5, 31))
    assert res.alerts[0].metric_observation_ids == (3, 2)

    # All banks missing in June -> no alert fires; reported as no_other_bank_with_value.
    all_missing = (observations[0], observations[2])
    res_all_missing = evaluate_alerts(all_missing, date(2026, 6, 30), (rule,))
    assert res_all_missing.alerts == ()
    assert res_all_missing.evaluated_checks == 0
    assert [(c.institution_code, c.reason) for c in res_all_missing.not_evaluated] == [
        ("bank_a", "no_other_bank_with_value"),
        ("bank_b", "no_other_bank_with_value"),
    ]

    # Only peer in June is PROXY -> excluded, so bank_b does not fire and bank_a is not_comparable.
    proxy_peer = (
        observations[0],
        AlertObservation(
            "loans_to_deposits", "bank_a", date(2026, 6, 30), Decimal("0.8"), "PROXY", 1, 2
        ),
        observations[2],
    )
    res_proxy_peer = evaluate_alerts(proxy_peer, date(2026, 6, 30), (rule,))
    assert res_proxy_peer.alerts == ()
    assert [(c.institution_code, c.reason) for c in res_proxy_peer.not_evaluated] == [
        ("bank_a", "not_comparable"),
        ("bank_b", "no_other_bank_with_value"),
    ]

    # Bank missing in both May and June -> missing_previous_month.
    # Bank with PROXY in May and missing in June -> not_comparable.
    extra = (
        observations[1],
        AlertObservation(
            "loans_to_deposits", "bank_c", date(2026, 5, 31), Decimal("0.7"), "PROXY", 1, 4
        ),
    )
    res_extra = evaluate_alerts(
        extra,
        date(2026, 6, 30),
        (rule,),
        covered_institutions=("bank_a", "bank_c", "bank_d"),
    )
    assert res_extra.alerts == ()
    assert res_extra.evaluated_checks == 1
    assert [(c.institution_code, c.reason) for c in res_extra.not_evaluated] == [
        ("bank_c", "not_comparable"),
        ("bank_d", "missing_previous_month"),
    ]


def test_stable_order_and_input_order_independence() -> None:
    rules = (
        _missing_rule(("loans_to_deposits", "loans_market_share")),
        _largest_change_rule(("loans_market_share", "loans_to_deposits")),
        _percentile_rule(("loans_to_deposits",)),
    )
    obs = (
        *_series(
            [*[f"0.{10 + i:02d}" for i in range(13)], "0.50"],
            metric_code="loans_to_deposits",
            institution_code="bank_b",
            start=(2025, 5),
            id_base=100,
        ),
        *_series(
            [*[f"0.{10 + i:02d}" for i in range(13)], "0.50"],
            metric_code="loans_market_share",
            institution_code="bank_a",
            start=(2025, 5),
            id_base=200,
        ),
        AlertObservation(
            "loans_market_share", "bank_b", date(2026, 5, 31), Decimal("0.20"), "EXACT", 1, 300
        ),
    )

    expected = evaluate_alerts(obs, date(2026, 6, 30), rules)
    shuffled = evaluate_alerts(
        tuple(reversed(obs)),
        date(2026, 6, 30),
        tuple(reversed(rules)),
        covered_institutions=("bank_b", "bank_a"),
    )

    assert shuffled == expected
    assert [(a.alert_code, a.metric_code, a.institution_code) for a in expected.alerts] == [
        ("historical_extreme", "loans_to_deposits", "bank_b"),
        ("largest_monthly_change", "loans_market_share", "bank_a"),
        ("largest_monthly_change", "loans_to_deposits", "bank_b"),
        ("missing_value", "loans_market_share", "bank_b"),
    ]
    not_eval_keys = [
        (c.alert_code, c.metric_code, c.institution_code) for c in expected.not_evaluated
    ]
    assert not_eval_keys == sorted(not_eval_keys)
    assert expected.total_checks == expected.evaluated_checks + len(expected.not_evaluated)


def test_alert_validation_guards_reject_malformed_inputs() -> None:
    with pytest.raises(ValueError, match="calendar month end"):
        AlertObservation(
            "loans_to_deposits", "bank_a", date(2026, 6, 15), Decimal("1"), "EXACT", 1, 1
        )
    with pytest.raises(ValueError, match="finite Decimal"):
        AlertObservation(
            "loans_to_deposits",
            "bank_a",
            date(2026, 6, 30),
            1.5,  # type: ignore[arg-type]
            "EXACT",
            1,
            1,
        )
    with pytest.raises(ValueError, match="exclude PROXY"):
        MissingValueRule("missing_value", 1, ("loans_to_deposits",), frozenset({"PROXY"}))
    with pytest.raises(ValueError, match="0 <= low < high <= 100"):
        PercentileExtremeRule(
            "historical_extreme",
            1,
            ("loans_to_deposits",),
            frozenset({"EXACT"}),
            36,
            13,
            Decimal("50"),
            Decimal("50"),
        )
    with pytest.raises(ValueError, match="between 1 and window_months - 2"):
        LargestChangeRule(
            "largest_monthly_change",
            1,
            ("loans_to_deposits",),
            frozenset({"EXACT"}),
            12,
            11,
        )

    obs = AlertObservation(
        "loans_to_deposits", "bank_a", date(2026, 6, 30), Decimal("1"), "EXACT", 1, 1
    )
    rule = _missing_rule()
    with pytest.raises(ValueError, match="duplicate observation"):
        evaluate_alerts((obs, obs), date(2026, 6, 30), (rule,))
    with pytest.raises(ValueError, match="duplicate alert code"):
        evaluate_alerts((obs,), date(2026, 6, 30), (rule, rule))
    with pytest.raises(ValueError, match="outside covered_institutions"):
        evaluate_alerts((obs,), date(2026, 6, 30), (rule,), covered_institutions=("bank_other",))


def test_changed_alerts_need_a_new_definition_version() -> None:
    document = load_analytics_document(Path("config/analytics.yml"))
    reviewed = {
        (item.code, item.definition_version): analytics_definition_hash(item)
        for item in document.alerts
    }
    assert reviewed == {
        ("historical_extreme", 1): (
            "fa660c38b5b91b72c73e09679560e06ca5c170b6378596b35e318306c75f0e59"
        ),
        ("largest_monthly_change", 1): (
            "b681926a96b9c22259cddd495e09a0a5431f894d90afcf9786942ee104635c60"
        ),
        ("missing_value", 1): (
            "e7066eccd45bc2d5db6cde5638a85a252cc2e84372f0aff10c4c821275241e81"
        ),
    }
    assert sha256(inspect.getsource(alerts_module).encode()).hexdigest() == (
        "957e20801cbcdcdad796a7cd666f8efefc5f5f7ea62b0d179c02fb64855cba8a"
    )
