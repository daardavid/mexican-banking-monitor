"""Pure midpoint ratio driver decomposition over published monthly values (ADR 0021)."""

from __future__ import annotations

import calendar
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from fractions import Fraction
from typing import Literal

from mx_bank_monitor.domain.metric_engine import round_half_even

type DriverUnavailableReason = Literal[
    "missing_current_month",
    "missing_previous_month",
    "not_comparable",
    "mixed_definition_version",
    "missing_role",
    "duplicate_role",
    "denominator_not_positive",
    "value_input_mismatch",
]

_FORBIDDEN_COMPARABILITIES = frozenset({"PROXY", "NOT_COMPARABLE"})
_VALUE_DECIMAL_PLACES = 18


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _is_month_end(value: date) -> bool:
    return value.day == calendar.monthrange(value.year, value.month)[1]


def previous_month_end(period_end: date) -> date:
    """Return the immediately preceding calendar month end."""
    period_arg: object = period_end
    if type(period_arg) is not date or not _is_month_end(period_end):
        raise ValueError("period_end must be a calendar month end")
    if period_end.month == 1:
        return _month_end(period_end.year - 1, 12)
    return _month_end(period_end.year, period_end.month - 1)


@dataclass(frozen=True, slots=True)
class DriverInputFact:
    """One published lineage input used to calculate a monthly metric observation."""

    role: str
    concept_code: str
    value: Decimal
    institution_code: str | None = None
    period_end: date | None = None

    def __post_init__(self) -> None:
        role_arg: object = self.role
        if type(role_arg) is not str or not self.role.strip():
            raise ValueError("role must be a non-empty string")
        concept_arg: object = self.concept_code
        if type(concept_arg) is not str or not self.concept_code.strip():
            raise ValueError("concept_code must be a non-empty string")
        value_arg: object = self.value
        if type(value_arg) is not Decimal or not self.value.is_finite():
            raise ValueError("value must be a finite Decimal")
        if self.institution_code is not None:
            inst_arg: object = self.institution_code
            if type(inst_arg) is not str or not self.institution_code.strip():
                raise ValueError("institution_code must be a non-empty string when set")
        if self.period_end is not None:
            period_arg: object = self.period_end
            if type(period_arg) is not date or not _is_month_end(self.period_end):
                raise ValueError("period_end must be a calendar month end when set")


@dataclass(frozen=True, slots=True)
class DriverObservation:
    """One published monthly metric observation together with its lineage inputs."""

    period_end: date
    metric_value: Decimal
    comparability: str
    metric_definition_version: int
    metric_observation_id: int
    inputs: tuple[DriverInputFact, ...]

    def __post_init__(self) -> None:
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
        inputs_arg: object = self.inputs
        if not isinstance(inputs_arg, tuple):
            raise ValueError("inputs must be a tuple of DriverInputFact")


@dataclass(frozen=True, slots=True)
class RatioDriverResult:
    """Exact midpoint decomposition of one month-over-month ratio change."""

    previous_period: date
    current_period: date
    numerator_effect: Fraction | None
    denominator_effect: Fraction | None
    total_change: Fraction | None
    reason: DriverUnavailableReason | None
    previous_numerator: DriverInputFact | None
    previous_denominator: DriverInputFact | None
    current_numerator: DriverInputFact | None
    current_denominator: DriverInputFact | None
    metric_observation_ids: tuple[int, ...]


def _unavailable(
    previous_period: date,
    current_period: date,
    reason: DriverUnavailableReason,
) -> RatioDriverResult:
    return RatioDriverResult(
        previous_period=previous_period,
        current_period=current_period,
        numerator_effect=None,
        denominator_effect=None,
        total_change=None,
        reason=reason,
        previous_numerator=None,
        previous_denominator=None,
        current_numerator=None,
        current_denominator=None,
        metric_observation_ids=(),
    )


def _extract_roles(
    observation: DriverObservation,
    numerator_role: str,
    denominator_role: str,
) -> tuple[DriverInputFact | None, DriverInputFact | None, DriverUnavailableReason | None]:
    by_role: dict[str, DriverInputFact] = {}
    for fact in observation.inputs:
        if fact.role in by_role:
            return None, None, "duplicate_role"
        by_role[fact.role] = fact
    numerator = by_role.get(numerator_role)
    denominator = by_role.get(denominator_role)
    if numerator is None or denominator is None:
        return None, None, "missing_role"
    return numerator, denominator, None


def _validate_driver_arguments(
    target_period: date,
    numerator_role: str,
    denominator_role: str,
    constant_offset: int,
    allowed_comparabilities: Collection[str],
) -> frozenset[str]:
    period_arg: object = target_period
    if type(period_arg) is not date or not _is_month_end(target_period):
        raise ValueError("target_period must be a calendar month end")
    num_arg: object = numerator_role
    if type(num_arg) is not str or not numerator_role.strip():
        raise ValueError("numerator_role must be a non-empty string")
    den_arg: object = denominator_role
    if type(den_arg) is not str or not denominator_role.strip():
        raise ValueError("denominator_role must be a non-empty string")
    if numerator_role == denominator_role:
        raise ValueError("numerator_role and denominator_role must be different")
    offset_arg: object = constant_offset
    if type(offset_arg) is not int:
        raise ValueError("constant_offset must be an integer")
    allowed = frozenset(allowed_comparabilities)
    if not allowed or (allowed & _FORBIDDEN_COMPARABILITIES):
        raise ValueError(
            "allowed_comparabilities must be non-empty and exclude PROXY and NOT_COMPARABLE"
        )
    return allowed


def calculate_ratio_input_effects(
    observations: Sequence[DriverObservation],
    target_period: date,
    *,
    numerator_role: str,
    denominator_role: str,
    constant_offset: int = 0,
    allowed_comparabilities: Collection[str] = frozenset({"EXACT"}),
) -> RatioDriverResult:
    """Decompose a monthly ratio change into exact numerator and denominator midpoint effects.

    With ``(N0, D0)`` for the previous month and ``(N1, D1)`` for ``target_period``:
    - numerator effect: ``(N1 - N0) * (1 / D0 + 1 / D1) / 2``
    - denominator effect: ``(N0 + N1) / 2 * (1 / D1 - 1 / D0)``
    Their exact sum in ``Fraction`` is ``N1 / D1 - N0 / D0``. Input order does not matter.
    """
    allowed = _validate_driver_arguments(
        target_period,
        numerator_role,
        denominator_role,
        constant_offset,
        allowed_comparabilities,
    )
    by_period: dict[date, DriverObservation] = {}
    for item in observations:
        if item.period_end in by_period:
            raise ValueError(f"duplicate period_end: {item.period_end.isoformat()}")
        by_period[item.period_end] = item

    previous_period = previous_month_end(target_period)
    current = by_period.get(target_period)
    if current is None:
        return _unavailable(previous_period, target_period, "missing_current_month")
    previous = by_period.get(previous_period)
    if previous is None:
        return _unavailable(previous_period, target_period, "missing_previous_month")
    if previous.comparability not in allowed or current.comparability not in allowed:
        return _unavailable(previous_period, target_period, "not_comparable")
    if previous.metric_definition_version != current.metric_definition_version:
        return _unavailable(previous_period, target_period, "mixed_definition_version")

    prev_num, prev_den, prev_reason = _extract_roles(previous, numerator_role, denominator_role)
    if prev_reason is not None:
        return _unavailable(previous_period, target_period, prev_reason)
    curr_num, curr_den, curr_reason = _extract_roles(current, numerator_role, denominator_role)
    if curr_reason is not None:
        return _unavailable(previous_period, target_period, curr_reason)

    assert prev_num is not None and prev_den is not None
    assert curr_num is not None and curr_den is not None

    if prev_den.value <= 0 or curr_den.value <= 0:
        return _unavailable(previous_period, target_period, "denominator_not_positive")

    n0 = Fraction(prev_num.value)
    d0 = Fraction(prev_den.value)
    n1 = Fraction(curr_num.value)
    d1 = Fraction(curr_den.value)
    offset = Fraction(constant_offset)

    expected_prev = round_half_even(n0 / d0 + offset, _VALUE_DECIMAL_PLACES)
    expected_curr = round_half_even(n1 / d1 + offset, _VALUE_DECIMAL_PLACES)
    if expected_prev != previous.metric_value or expected_curr != current.metric_value:
        return _unavailable(previous_period, target_period, "value_input_mismatch")

    inv_d0 = Fraction(1) / d0
    inv_d1 = Fraction(1) / d1
    numerator_effect = (n1 - n0) * (inv_d0 + inv_d1) / 2
    denominator_effect = (n0 + n1) / 2 * (inv_d1 - inv_d0)
    total_change = n1 / d1 - n0 / d0
    return RatioDriverResult(
        previous_period=previous_period,
        current_period=target_period,
        numerator_effect=numerator_effect,
        denominator_effect=denominator_effect,
        total_change=total_change,
        reason=None,
        previous_numerator=prev_num,
        previous_denominator=prev_den,
        current_numerator=curr_num,
        current_denominator=curr_den,
        metric_observation_ids=(previous.metric_observation_id, current.metric_observation_id),
    )
