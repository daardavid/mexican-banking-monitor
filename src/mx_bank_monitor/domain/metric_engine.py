"""Registry and exact arithmetic of versioned metrics (ADR 0013)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from types import MappingProxyType


@dataclass(frozen=True, slots=True)
class MetricImplementation:
    """A formula and the exact input roles that its metric definition must declare."""

    roles: frozenset[str]
    calculate: Callable[..., Fraction]
    uses_month: bool = False

    def value(self, inputs: Mapping[str, Decimal], month: int) -> Fraction:
        """Apply the formula to the inputs of one observation of the given calendar month."""
        return self.calculate(inputs, month) if self.uses_month else self.calculate(inputs)


class MetricUndefinedError(ValueError):
    """The inputs exist, but the metric has no economic meaning for them."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _loans_to_deposits(inputs: Mapping[str, Decimal]) -> Fraction:
    denominator = inputs["denominator"]
    if denominator <= 0:
        raise MetricUndefinedError("denominator_not_positive")
    return Fraction(inputs["numerator"]) / Fraction(denominator)


def _market_share(inputs: Mapping[str, Decimal]) -> Fraction:
    denominator = inputs["denominator"]
    if denominator <= 0:
        raise MetricUndefinedError("denominator_not_positive")
    numerator = inputs["numerator"]
    if numerator < 0:
        raise MetricUndefinedError("numerator_negative")
    return Fraction(numerator) / Fraction(denominator)


def _growth(inputs: Mapping[str, Decimal]) -> Fraction:
    base = inputs["base"]
    if base <= 0:
        raise MetricUndefinedError("base_not_positive")
    current = inputs["current"]
    if current < 0:
        raise MetricUndefinedError("current_negative")
    return Fraction(current) / Fraction(base) - 1


def _delinquency_ratio(inputs: Mapping[str, Decimal]) -> Fraction:
    stage_3 = inputs["stage_3"]
    if stage_3 < 0:
        raise MetricUndefinedError("numerator_negative")
    stages_1_2 = inputs["stages_1_2"]
    if stages_1_2 < 0:
        raise MetricUndefinedError("stages_1_2_negative")
    total = Fraction(stages_1_2) + Fraction(stage_3)
    if total <= 0:
        raise MetricUndefinedError("denominator_not_positive")
    return Fraction(stage_3) / total


_YEAR = 12


def _return_on_average_balance(inputs: Mapping[str, Decimal], month: int) -> Fraction:
    """Divide the net income of twelve months by the average of their month-end balances."""
    income = Fraction(0)
    for back in range(_YEAR):
        income += Fraction(inputs[f"income_m{back:02d}"])
        # January is already a monthly flow; any other month still holds the earlier ones.
        if (month - 1 - back) % _YEAR != 0:
            income -= Fraction(inputs[f"income_m{back + 1:02d}"])
    total = sum((Fraction(inputs[f"balance_m{back:02d}"]) for back in range(_YEAR)), Fraction(0))
    if total <= 0:
        raise MetricUndefinedError("denominator_not_positive")
    return income * _YEAR / total


# Changing the result of an implementation requires a new metric definition version.
METRIC_IMPLEMENTATIONS: Mapping[str, MetricImplementation] = MappingProxyType(
    {
        "loans_to_deposits": MetricImplementation(
            frozenset({"numerator", "denominator"}), _loans_to_deposits
        ),
        "market_share": MetricImplementation(
            frozenset({"numerator", "denominator"}), _market_share
        ),
        "growth": MetricImplementation(frozenset({"current", "base"}), _growth),
        "delinquency_ratio": MetricImplementation(
            frozenset({"stage_3", "stages_1_2"}), _delinquency_ratio
        ),
        "return_on_average_balance": MetricImplementation(
            frozenset(f"income_m{back:02d}" for back in range(_YEAR + 1))
            | frozenset(f"balance_m{back:02d}" for back in range(_YEAR)),
            _return_on_average_balance,
            uses_month=True,
        ),
    }
)


def round_half_even(value: Fraction, decimal_places: int) -> Decimal:
    """Round an exact fraction once, without an intermediate decimal precision."""
    scaled = round(value * 10**decimal_places)
    digits = tuple(int(digit) for digit in str(abs(scaled)))
    return Decimal((int(scaled < 0), digits, -decimal_places))
