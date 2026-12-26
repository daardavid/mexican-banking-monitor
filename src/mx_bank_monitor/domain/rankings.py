"""Pure comparable monthly bank ranking over published values (ADR 0020)."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

type RankingUnavailableReason = Literal[
    "not_enough_banks",
    "mixed_scope",
    "mixed_definition_version",
]

_FORBIDDEN_COMPARABILITIES = frozenset({"PROXY", "NOT_COMPARABLE"})


@dataclass(frozen=True, slots=True)
class RankingObservation:
    """One covered bank's observation (or missing status) for a metric and month."""

    institution_code: str
    metric_value: Decimal | None = None
    comparability: str | None = None
    reporting_scope_code: str | None = None
    metric_definition_version: int | None = None
    metric_observation_id: int | None = None

    def __post_init__(self) -> None:
        code: object = self.institution_code
        if type(code) is not str or not self.institution_code.strip():
            raise ValueError("institution_code must be a non-empty string")
        if self.metric_value is None:
            if any(
                field is not None
                for field in (
                    self.comparability,
                    self.reporting_scope_code,
                    self.metric_definition_version,
                    self.metric_observation_id,
                )
            ):
                raise ValueError("missing metric_value must not include observation metadata")
            return

        value: object = self.metric_value
        if type(value) is not Decimal or not self.metric_value.is_finite():
            raise ValueError("metric_value must be a finite Decimal")
        comp: object = self.comparability
        if (
            self.comparability is None
            or type(comp) is not str
            or not self.comparability.strip()
        ):
            raise ValueError("comparability must be a non-empty string")
        scope: object = self.reporting_scope_code
        if (
            self.reporting_scope_code is None
            or type(scope) is not str
            or not self.reporting_scope_code.strip()
        ):
            raise ValueError("reporting_scope_code must be a non-empty string")
        version: object = self.metric_definition_version
        if (
            self.metric_definition_version is None
            or type(version) is not int
            or self.metric_definition_version < 1
        ):
            raise ValueError("metric_definition_version must be a positive integer")
        obs_id: object = self.metric_observation_id
        if (
            self.metric_observation_id is None
            or type(obs_id) is not int
            or self.metric_observation_id < 1
        ):
            raise ValueError("metric_observation_id must be a positive integer")


@dataclass(frozen=True, slots=True)
class _ObservedBank:
    institution_code: str
    metric_value: Decimal
    comparability: str
    reporting_scope_code: str
    metric_definition_version: int
    metric_observation_id: int


@dataclass(frozen=True, slots=True)
class RankingEntry:
    """One ranked bank in a strict comparable monthly ranking."""

    position: int
    institution_code: str
    metric_value: Decimal
    metric_observation_id: int


@dataclass(frozen=True, slots=True)
class ComparableRankingResult:
    """Strict comparable ranking and explicit coverage for one metric and month."""

    entries: tuple[RankingEntry, ...]
    reason: RankingUnavailableReason | None
    banks_participating: int
    banks_covered: int
    excluded_comparability_banks: tuple[str, ...]
    missing_value_banks: tuple[str, ...]
    reporting_scope_code: str | None
    metric_definition_version: int | None
    metric_observation_ids: tuple[int, ...]


def _split_observations(
    observations: Sequence[RankingObservation],
) -> tuple[int, tuple[_ObservedBank, ...], tuple[str, ...]]:
    by_institution: dict[str, RankingObservation] = {}
    for item in observations:
        if item.institution_code in by_institution:
            raise ValueError(f"duplicate institution_code: {item.institution_code}")
        by_institution[item.institution_code] = item

    observed: list[_ObservedBank] = []
    missing: list[str] = []
    for code in sorted(by_institution):
        item = by_institution[code]
        if item.metric_value is None:
            missing.append(code)
            continue
        assert item.comparability is not None
        assert item.reporting_scope_code is not None
        assert item.metric_definition_version is not None
        assert item.metric_observation_id is not None
        observed.append(
            _ObservedBank(
                institution_code=item.institution_code,
                metric_value=item.metric_value,
                comparability=item.comparability,
                reporting_scope_code=item.reporting_scope_code,
                metric_definition_version=item.metric_definition_version,
                metric_observation_id=item.metric_observation_id,
            )
        )
    return len(by_institution), tuple(observed), tuple(missing)


def _assign_competition_positions(
    participating: Sequence[_ObservedBank],
) -> tuple[RankingEntry, ...]:
    ordered = sorted(
        participating,
        # copy_negate flips the sign bit without applying decimal context precision.
        key=lambda item: (item.metric_value.copy_negate(), item.institution_code),
    )
    entries: list[RankingEntry] = []
    previous_value: Decimal | None = None
    current_position = 0
    for index, item in enumerate(ordered, start=1):
        if previous_value is None or item.metric_value != previous_value:
            current_position = index
            previous_value = item.metric_value
        entries.append(
            RankingEntry(
                position=current_position,
                institution_code=item.institution_code,
                metric_value=item.metric_value,
                metric_observation_id=item.metric_observation_id,
            )
        )
    return tuple(entries)


def calculate_comparable_ranking(
    observations: Sequence[RankingObservation],
    *,
    minimum_banks: int = 2,
    allowed_comparabilities: Collection[str] = frozenset({"EXACT"}),
) -> ComparableRankingResult:
    """Rank covered banks for one metric and month using exact descending values.

    Only observations with an allowed comparability take part. Participating observations must
    share one reporting scope and one metric definition version; otherwise no ranking is
    produced. Equal exact values share a competition position (1, 2, 2, 4) and are ordered by
    institution code. Input order does not affect the result.
    """
    min_banks_arg: object = minimum_banks
    if type(min_banks_arg) is not int or minimum_banks < 2:
        raise ValueError("minimum_banks must be an integer greater than or equal to 2")
    allowed = frozenset(allowed_comparabilities)
    if not allowed or (allowed & _FORBIDDEN_COMPARABILITIES):
        raise ValueError(
            "allowed_comparabilities must be non-empty and exclude PROXY and NOT_COMPARABLE"
        )

    banks_covered, observed, missing_codes = _split_observations(observations)
    excluded_codes = tuple(
        item.institution_code for item in observed if item.comparability not in allowed
    )
    participating = tuple(item for item in observed if item.comparability in allowed)

    scopes = {item.reporting_scope_code for item in participating}
    if len(scopes) > 1:
        return ComparableRankingResult(
            entries=(),
            reason="mixed_scope",
            banks_participating=len(participating),
            banks_covered=banks_covered,
            excluded_comparability_banks=excluded_codes,
            missing_value_banks=missing_codes,
            reporting_scope_code=None,
            metric_definition_version=None,
            metric_observation_ids=(),
        )

    scope_code = next(iter(scopes)) if scopes else None
    versions = {item.metric_definition_version for item in participating}
    if len(versions) > 1:
        return ComparableRankingResult(
            entries=(),
            reason="mixed_definition_version",
            banks_participating=len(participating),
            banks_covered=banks_covered,
            excluded_comparability_banks=excluded_codes,
            missing_value_banks=missing_codes,
            reporting_scope_code=scope_code,
            metric_definition_version=None,
            metric_observation_ids=(),
        )

    definition_version = next(iter(versions)) if versions else None
    if len(participating) < minimum_banks:
        return ComparableRankingResult(
            entries=(),
            reason="not_enough_banks",
            banks_participating=len(participating),
            banks_covered=banks_covered,
            excluded_comparability_banks=excluded_codes,
            missing_value_banks=missing_codes,
            reporting_scope_code=scope_code,
            metric_definition_version=definition_version,
            metric_observation_ids=(),
        )

    entries = _assign_competition_positions(participating)
    return ComparableRankingResult(
        entries=entries,
        reason=None,
        banks_participating=len(entries),
        banks_covered=banks_covered,
        excluded_comparability_banks=excluded_codes,
        missing_value_banks=missing_codes,
        reporting_scope_code=scope_code,
        metric_definition_version=definition_version,
        metric_observation_ids=tuple(entry.metric_observation_id for entry in entries),
    )
