"""Pure deterministic alert evaluation over published monthly metric values (ADR 0021)."""

from __future__ import annotations

import calendar
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal

from mx_bank_monitor.domain.drivers import previous_month_end
from mx_bank_monitor.domain.percentiles import (
    HistoricalObservation,
    calculate_historical_percentile,
)

type AlertNotEvaluatedReason = Literal[
    "missing_value",
    "missing_previous_month",
    "not_comparable",
    "mixed_definition_version",
    "not_enough_history",
    "no_other_bank_with_value",
]

_FORBIDDEN_COMPARABILITIES = frozenset({"PROXY", "NOT_COMPARABLE"})
_EXACT_DECIMAL_PRECISION = 60


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _is_month_end(value: date) -> bool:
    return value.day == calendar.monthrange(value.year, value.month)[1]


def _window_start(target_period: date, window_months: int) -> date:
    total_months = target_period.year * 12 + (target_period.month - 1)
    start_year, start_month_zero = divmod(total_months - (window_months - 1), 12)
    return _month_end(start_year, start_month_zero + 1)


def _exact_subtract(left: Decimal, right: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = _EXACT_DECIMAL_PRECISION
        return left - right


def _validate_rule_common(
    code: str,
    definition_version: int,
    metric_codes: tuple[str, ...],
    allowed_comparabilities: frozenset[str],
) -> None:
    code_arg: object = code
    if type(code_arg) is not str or not code.strip():
        raise ValueError("code must be a non-empty string")
    ver_arg: object = definition_version
    if type(ver_arg) is not int or definition_version < 1:
        raise ValueError("definition_version must be a positive integer")
    if not metric_codes or len(set(metric_codes)) != len(metric_codes):
        raise ValueError("metric_codes must be non-empty and unique")
    for metric_code in metric_codes:
        metric_arg: object = metric_code
        if type(metric_arg) is not str or not metric_code.strip():
            raise ValueError("metric_codes entries must be non-empty strings")
    if not allowed_comparabilities or (allowed_comparabilities & _FORBIDDEN_COMPARABILITIES):
        raise ValueError(
            "allowed_comparabilities must be non-empty and exclude PROXY and NOT_COMPARABLE"
        )


@dataclass(frozen=True, slots=True)
class AlertObservation:
    """One published monthly metric value for a bank and metric."""

    metric_code: str
    institution_code: str
    period_end: date
    metric_value: Decimal
    comparability: str
    metric_definition_version: int
    metric_observation_id: int

    def __post_init__(self) -> None:
        metric_arg: object = self.metric_code
        if type(metric_arg) is not str or not self.metric_code.strip():
            raise ValueError("metric_code must be a non-empty string")
        inst_arg: object = self.institution_code
        if type(inst_arg) is not str or not self.institution_code.strip():
            raise ValueError("institution_code must be a non-empty string")
        period_arg: object = self.period_end
        if type(period_arg) is not date or not _is_month_end(self.period_end):
            raise ValueError("period_end must be a calendar month end")
        value_arg: object = self.metric_value
        if type(value_arg) is not Decimal or not self.metric_value.is_finite():
            raise ValueError("metric_value must be a finite Decimal")
        comp_arg: object = self.comparability
        if type(comp_arg) is not str or not self.comparability.strip():
            raise ValueError("comparability must be a non-empty string")
        version_arg: object = self.metric_definition_version
        if type(version_arg) is not int or self.metric_definition_version < 1:
            raise ValueError("metric_definition_version must be a positive integer")
        obs_id_arg: object = self.metric_observation_id
        if type(obs_id_arg) is not int or self.metric_observation_id < 1:
            raise ValueError("metric_observation_id must be a positive integer")


@dataclass(frozen=True, slots=True)
class PercentileExtremeRule:
    """Fires when a bank's historical percentile is at or below low or at or above high."""

    code: str
    definition_version: int
    metric_codes: tuple[str, ...]
    allowed_comparabilities: frozenset[str]
    window_months: int
    minimum_observations: int
    low: Decimal
    high: Decimal

    def __post_init__(self) -> None:
        _validate_rule_common(
            self.code,
            self.definition_version,
            self.metric_codes,
            self.allowed_comparabilities,
        )
        win_arg: object = self.window_months
        if type(win_arg) is not int or self.window_months < 1:
            raise ValueError("window_months must be a positive integer")
        min_arg: object = self.minimum_observations
        if (
            type(min_arg) is not int
            or self.minimum_observations < 1
            or self.minimum_observations > self.window_months
        ):
            raise ValueError("minimum_observations must be between 1 and window_months")
        low_arg: object = self.low
        high_arg: object = self.high
        if type(low_arg) is not Decimal or not self.low.is_finite():
            raise ValueError("low must be a finite Decimal")
        if type(high_arg) is not Decimal or not self.high.is_finite():
            raise ValueError("high must be a finite Decimal")
        if self.low < 0 or self.high > 100 or self.low >= self.high:
            raise ValueError("low and high must satisfy 0 <= low < high <= 100")


@dataclass(frozen=True, slots=True)
class LargestChangeRule:
    """Fires when the current monthly change is strictly larger than all earlier ones in window."""

    code: str
    definition_version: int
    metric_codes: tuple[str, ...]
    allowed_comparabilities: frozenset[str]
    window_months: int
    minimum_changes: int

    def __post_init__(self) -> None:
        _validate_rule_common(
            self.code,
            self.definition_version,
            self.metric_codes,
            self.allowed_comparabilities,
        )
        win_arg: object = self.window_months
        if type(win_arg) is not int or self.window_months < 3:
            raise ValueError("window_months must be an integer greater than or equal to 3")
        min_arg: object = self.minimum_changes
        if (
            type(min_arg) is not int
            or self.minimum_changes < 1
            or self.minimum_changes > self.window_months - 2
        ):
            raise ValueError("minimum_changes must be between 1 and window_months - 2")


@dataclass(frozen=True, slots=True)
class MissingValueRule:
    """Fires when a bank had a value last month, none this month, and another bank has one."""

    code: str
    definition_version: int
    metric_codes: tuple[str, ...]
    allowed_comparabilities: frozenset[str]

    def __post_init__(self) -> None:
        _validate_rule_common(
            self.code,
            self.definition_version,
            self.metric_codes,
            self.allowed_comparabilities,
        )


type AlertRule = PercentileExtremeRule | LargestChangeRule | MissingValueRule


@dataclass(frozen=True, slots=True)
class PercentileExtremeFacts:
    """Facts that triggered a percentile_extreme alert."""

    percentile: Decimal
    observations_used: int
    window_months: int
    low: Decimal
    high: Decimal
    side: Literal["low", "high"]


@dataclass(frozen=True, slots=True)
class LargestChangeFacts:
    """Facts that triggered a largest_change alert."""

    change: Decimal
    previous_period: date
    largest_earlier_change: Decimal
    largest_earlier_change_period: date
    earlier_changes_count: int
    window_months: int


@dataclass(frozen=True, slots=True)
class MissingValueFacts:
    """Facts that triggered a missing_value alert."""

    last_period_end: date


type AlertFacts = PercentileExtremeFacts | LargestChangeFacts | MissingValueFacts


@dataclass(frozen=True, slots=True)
class TriggeredAlert:
    """One deterministic alert that fired for a rule, metric, bank, and month."""

    alert_code: str
    definition_version: int
    metric_code: str
    institution_code: str
    period_end: date
    facts: AlertFacts
    metric_observation_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class NotEvaluatedCheck:
    """One (rule, metric, bank) check that could not be evaluated, with its reason."""

    alert_code: str
    definition_version: int
    metric_code: str
    institution_code: str
    period_end: date
    reason: AlertNotEvaluatedReason


@dataclass(frozen=True, slots=True)
class AlertEvaluationResult:
    """Triggered alerts and explicit evaluation coverage for one month."""

    period_end: date
    alerts: tuple[TriggeredAlert, ...]
    not_evaluated: tuple[NotEvaluatedCheck, ...]
    evaluated_checks: int
    total_checks: int


@dataclass(frozen=True, slots=True)
class _MonthlyChange:
    previous: AlertObservation
    current: AlertObservation
    change: Decimal


def _evaluate_percentile_extreme(
    rule: PercentileExtremeRule,
    metric_code: str,
    institution_code: str,
    target_period: date,
    series: Mapping[date, AlertObservation],
) -> tuple[TriggeredAlert | None, AlertNotEvaluatedReason | None]:
    hist_observations = tuple(
        HistoricalObservation(
            period_end=item.period_end,
            metric_value=item.metric_value,
            comparability=item.comparability,
            metric_definition_version=item.metric_definition_version,
            metric_observation_id=item.metric_observation_id,
        )
        for item in series.values()
    )
    result = calculate_historical_percentile(
        hist_observations,
        target_period,
        window_months=rule.window_months,
        minimum_observations=rule.minimum_observations,
        allowed_comparabilities=rule.allowed_comparabilities,
    )
    if result.percentile is None:
        assert result.reason is not None
        return None, result.reason

    side: Literal["low", "high"] | None = None
    if result.percentile <= rule.low:
        side = "low"
    elif result.percentile >= rule.high:
        side = "high"
    if side is None:
        return None, None
    return (
        TriggeredAlert(
            alert_code=rule.code,
            definition_version=rule.definition_version,
            metric_code=metric_code,
            institution_code=institution_code,
            period_end=target_period,
            facts=PercentileExtremeFacts(
                percentile=result.percentile,
                observations_used=result.observations_used,
                window_months=rule.window_months,
                low=rule.low,
                high=rule.high,
                side=side,
            ),
            metric_observation_ids=result.metric_observation_ids,
        ),
        None,
    )


def _evaluate_largest_change(
    rule: LargestChangeRule,
    metric_code: str,
    institution_code: str,
    target_period: date,
    series: Mapping[date, AlertObservation],
) -> tuple[TriggeredAlert | None, AlertNotEvaluatedReason | None]:
    current = series.get(target_period)
    if current is None:
        return None, "missing_value"
    if current.comparability not in rule.allowed_comparabilities:
        return None, "not_comparable"

    prev_period = previous_month_end(target_period)
    previous = series.get(prev_period)
    if previous is None:
        return None, "missing_previous_month"
    if previous.comparability not in rule.allowed_comparabilities:
        return None, "not_comparable"
    if previous.metric_definition_version != current.metric_definition_version:
        return None, "mixed_definition_version"

    window_start = _window_start(target_period, rule.window_months)
    earlier_changes: list[_MonthlyChange] = []
    for period in sorted(series):
        if period <= window_start or period > prev_period:
            continue
        earlier_curr = series[period]
        earlier_prev = series.get(previous_month_end(period))
        if earlier_prev is None:
            continue
        if (
            earlier_prev.comparability not in rule.allowed_comparabilities
            or earlier_curr.comparability not in rule.allowed_comparabilities
        ):
            continue
        if (
            earlier_prev.metric_definition_version != current.metric_definition_version
            or earlier_curr.metric_definition_version != current.metric_definition_version
        ):
            continue
        earlier_changes.append(
            _MonthlyChange(
                previous=earlier_prev,
                current=earlier_curr,
                change=_exact_subtract(earlier_curr.metric_value, earlier_prev.metric_value),
            )
        )

    if len(earlier_changes) < rule.minimum_changes:
        return None, "not_enough_history"

    current_change = _exact_subtract(current.metric_value, previous.metric_value)
    largest_earlier = max(
        earlier_changes,
        key=lambda item: (item.change.copy_abs(), item.current.period_end),
    )
    if current_change.copy_abs() <= largest_earlier.change.copy_abs():
        return None, None

    used_by_period: dict[date, int] = {
        previous.period_end: previous.metric_observation_id,
        current.period_end: current.metric_observation_id,
    }
    for change_item in earlier_changes:
        used_by_period[change_item.previous.period_end] = (
            change_item.previous.metric_observation_id
        )
        used_by_period[change_item.current.period_end] = (
            change_item.current.metric_observation_id
        )
    obs_ids = tuple(used_by_period[period] for period in sorted(used_by_period))
    return (
        TriggeredAlert(
            alert_code=rule.code,
            definition_version=rule.definition_version,
            metric_code=metric_code,
            institution_code=institution_code,
            period_end=target_period,
            facts=LargestChangeFacts(
                change=current_change,
                previous_period=prev_period,
                largest_earlier_change=largest_earlier.change,
                largest_earlier_change_period=largest_earlier.current.period_end,
                earlier_changes_count=len(earlier_changes),
                window_months=rule.window_months,
            ),
            metric_observation_ids=obs_ids,
        ),
        None,
    )


def _evaluate_missing_value(
    rule: MissingValueRule,
    metric_code: str,
    institution_code: str,
    target_period: date,
    series: Mapping[date, AlertObservation],
    metric_banks_at_target: Mapping[str, AlertObservation],
) -> tuple[TriggeredAlert | None, AlertNotEvaluatedReason | None]:
    current = series.get(target_period)
    if current is not None:
        if current.comparability not in rule.allowed_comparabilities:
            return None, "not_comparable"
        return None, None

    prev_period = previous_month_end(target_period)
    previous = series.get(prev_period)
    if previous is None:
        return None, "missing_previous_month"
    if previous.comparability not in rule.allowed_comparabilities:
        return None, "not_comparable"

    comparable_peers = tuple(
        metric_banks_at_target[other_code]
        for other_code in sorted(metric_banks_at_target)
        if other_code != institution_code
        and metric_banks_at_target[other_code].comparability in rule.allowed_comparabilities
    )
    if not comparable_peers:
        return None, "no_other_bank_with_value"

    obs_ids = (
        previous.metric_observation_id,
        *(peer.metric_observation_id for peer in comparable_peers),
    )
    return (
        TriggeredAlert(
            alert_code=rule.code,
            definition_version=rule.definition_version,
            metric_code=metric_code,
            institution_code=institution_code,
            period_end=target_period,
            facts=MissingValueFacts(last_period_end=prev_period),
            metric_observation_ids=obs_ids,
        ),
        None,
    )


def evaluate_alerts(
    observations: Sequence[AlertObservation],
    target_period: date,
    rules: Sequence[AlertRule],
    *,
    covered_institutions: Collection[str] | None = None,
) -> AlertEvaluationResult:
    """Evaluate all alert rules for one month across all covered banks and metrics.

    Returns triggered alerts and every check that could not be evaluated, both ordered stably by
    ``(alert_code, metric_code, institution_code)``. Input order does not affect the result.
    """
    period_arg: object = target_period
    if type(period_arg) is not date or not _is_month_end(target_period):
        raise ValueError("target_period must be a calendar month end")

    rules_by_code: dict[str, AlertRule] = {}
    for rule in rules:
        if rule.code in rules_by_code:
            raise ValueError(f"duplicate alert code: {rule.code}")
        rules_by_code[rule.code] = rule

    by_metric_bank: dict[tuple[str, str], dict[date, AlertObservation]] = {}
    at_target_by_metric: dict[str, dict[str, AlertObservation]] = {}
    observed_institutions: set[str] = set()
    for obs in observations:
        series = by_metric_bank.setdefault((obs.metric_code, obs.institution_code), {})
        if obs.period_end in series:
            raise ValueError(
                f"duplicate observation: {obs.metric_code}/{obs.institution_code}/"
                f"{obs.period_end.isoformat()}"
            )
        series[obs.period_end] = obs
        observed_institutions.add(obs.institution_code)
        if obs.period_end == target_period:
            at_target_by_metric.setdefault(obs.metric_code, {})[obs.institution_code] = obs

    if covered_institutions is None:
        banks = tuple(sorted(observed_institutions))
    else:
        cleaned: set[str] = set()
        for inst_code in covered_institutions:
            inst_arg: object = inst_code
            if type(inst_arg) is not str or not inst_code.strip():
                raise ValueError("covered_institutions entries must be non-empty strings")
            cleaned.add(inst_code)
        unknown = observed_institutions - cleaned
        if unknown:
            raise ValueError(
                f"observation institution outside covered_institutions: {sorted(unknown)[0]}"
            )
        banks = tuple(sorted(cleaned))

    alerts: list[TriggeredAlert] = []
    not_evaluated: list[NotEvaluatedCheck] = []
    evaluated_checks = 0
    total_checks = 0

    for alert_code in sorted(rules_by_code):
        rule = rules_by_code[alert_code]
        for metric_code in sorted(rule.metric_codes):
            target_banks = at_target_by_metric.get(metric_code, {})
            for institution_code in banks:
                total_checks += 1
                series = by_metric_bank.get((metric_code, institution_code), {})
                if isinstance(rule, PercentileExtremeRule):
                    alert, reason = _evaluate_percentile_extreme(
                        rule, metric_code, institution_code, target_period, series
                    )
                elif isinstance(rule, LargestChangeRule):
                    alert, reason = _evaluate_largest_change(
                        rule, metric_code, institution_code, target_period, series
                    )
                else:
                    alert, reason = _evaluate_missing_value(
                        rule, metric_code, institution_code, target_period, series, target_banks
                    )

                if reason is not None:
                    not_evaluated.append(
                        NotEvaluatedCheck(
                            alert_code=rule.code,
                            definition_version=rule.definition_version,
                            metric_code=metric_code,
                            institution_code=institution_code,
                            period_end=target_period,
                            reason=reason,
                        )
                    )
                else:
                    evaluated_checks += 1
                    if alert is not None:
                        alerts.append(alert)

    return AlertEvaluationResult(
        period_end=target_period,
        alerts=tuple(alerts),
        not_evaluated=tuple(not_evaluated),
        evaluated_checks=evaluated_checks,
        total_checks=total_checks,
    )
