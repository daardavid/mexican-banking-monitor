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
    calculate: Callable[[Mapping[str, Decimal]], Fraction]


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
    }
)


def round_half_even(value: Fraction, decimal_places: int) -> Decimal:
    """Round an exact fraction once, without an intermediate decimal precision."""
    scaled = round(value * 10**decimal_places)
    digits = tuple(int(digit) for digit in str(abs(scaled)))
    return Decimal((int(scaled < 0), digits, -decimal_places))
