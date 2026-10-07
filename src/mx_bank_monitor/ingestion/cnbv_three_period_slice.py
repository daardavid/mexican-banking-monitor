"""Reviewed PR20 three-period source slice of the CNBV Banca Múltiple series.

The target codes in this module are the ADR 0011 reviewed source selections.
They are exact source strings. They are not legal entities, canonical concepts,
reporting scopes, or dates. ``saldo`` stays an opaque source code: both
required codes are retained, and neither is chosen, preferred, or interpreted.

``parse_three_period_slice`` makes one historical pass. Every row first passes
full catalog closure, and only rows inside the selection are retained. Slice
checks run only after ZIP integrity, historical syntax, and full referential
closure have succeeded.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from itertools import product
from typing import Final

from mx_bank_monitor.ingestion.cnbv_historical_series import (
    ConceptCatalogRow,
    HistoricalSeriesRow,
    HistoricalSeriesScan,
    InstitutionCatalogRow,
    SourcePeriod,
    _historical_catalog_closure,
)
from mx_bank_monitor.ingestion.discovery import (
    ObservedRelease,
    SourceRowIdentityAmbiguousError,
    SourceSliceIncompleteError,
)

type SourceRowIdentity = tuple[str, str, str, str, str]
type ConceptualKey = tuple[str, str, str, str]

_SHA256_RE: Final = re.compile(r"[0-9a-f]{64}")
_REQUIRED_ROLES: Final = frozenset(
    {"concept_catalog", "historical_series_data", "institution_catalog"}
)


def _is_digits(value: object, min_length: int, max_length: int) -> bool:
    return (
        type(value) is str
        and value.isascii()
        and value.isdigit()
        and min_length <= len(value) <= max_length
    )


def _is_institution(value: object) -> bool:
    return _is_digits(value, 1, 6)


def _is_concept(value: object) -> bool:
    return _is_digits(value, 8, 8)


def _is_period(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        SourcePeriod.parse(value)
    except ValueError:
        return False
    return True


def _require_codes(values: object, label: str, valid: Callable[[object], bool]) -> None:
    if type(values) is not tuple or not values:
        raise TypeError(f"{label} must be a non-empty tuple of source codes")
    if not all(valid(value) for value in values):
        raise ValueError(f"{label} contains an invalid source code")
    if len(set(values)) != len(values):
        raise ValueError(f"{label} repeats a source code")


@dataclass(frozen=True, slots=True)
class SourceSelection:
    """Exact source codes to retain, in declaration order.

    Membership compares exact strings for ``sector``, ``entidad``,
    ``idconcepto``, and ``periodo.raw``. It never reads ``saldo``, ``valor``,
    or the line number, so every ``saldo`` row of a selected combination is
    retained for later validation.
    """

    sector: str
    institutions: tuple[str, ...]
    concepts: tuple[str, ...]
    periods: tuple[str, ...]
    _institution_set: frozenset[str] = field(init=False, repr=False, compare=False)
    _concept_set: frozenset[str] = field(init=False, repr=False, compare=False)
    _period_set: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not _is_digits(self.sector, 1, 6):
            raise ValueError("sector must be an ASCII digit source code")
        _require_codes(self.institutions, "institutions", _is_institution)
        _require_codes(self.concepts, "concepts", _is_concept)
        _require_codes(self.periods, "periods", _is_period)
        object.__setattr__(self, "_institution_set", frozenset(self.institutions))
        object.__setattr__(self, "_concept_set", frozenset(self.concepts))
        object.__setattr__(self, "_period_set", frozenset(self.periods))

    def selects(self, row: HistoricalSeriesRow) -> bool:
        return (
            row.entidad in self._institution_set
            and row.idconcepto in self._concept_set
            and row.periodo.raw in self._period_set
            and row.sector == self.sector
        )

    def conceptual_keys(self) -> tuple[ConceptualKey, ...]:
        """Every ``(sector, idconcepto, entidad, periodo)`` combination."""
        return tuple(
            (self.sector, concept, institution, period)
            for institution, concept, period in product(
                self.institutions, self.concepts, self.periods
            )
        )


# ADR 0011 "Reviewed vertical slice". Source selections only; PR21 owns mapping.
THREE_PERIOD_SELECTION: Final = SourceSelection(
    sector="40",
    institutions=("040012", "040072", "040127", "040058"),
    concepts=("40100185", "40100085", "40100013"),
    periods=("202604", "202605", "202606"),
)
REQUIRED_SALDO_CODES: Final = frozenset({"130", "133"})


def _period_key(period: SourcePeriod) -> tuple[int, int]:
    return (period.year, period.month)


class _SliceScratch:
    """Provisional selected rows keyed by five-field source identity.

    ``HistoricalSeriesRow`` admits only two ``saldo`` codes and a repeated
    identity is never stored, so retention is bounded by twice the number of
    selected combinations. The first repeated identity is recorded and reported
    only after the whole source has validated. The source period range covers
    every observed row, selected or not, and keeps only its two bounds.
    """

    __slots__ = ("_period_max", "_period_min", "_repeat", "_rows", "_selection")

    def __init__(self, selection: SourceSelection) -> None:
        self._selection = selection
        self._rows: dict[SourceRowIdentity, HistoricalSeriesRow] = {}
        self._repeat: tuple[int, int] | None = None
        self._period_min: SourcePeriod | None = None
        self._period_max: SourcePeriod | None = None

    def observe(self, row: HistoricalSeriesRow) -> None:
        period = row.periodo
        if self._period_min is None or _period_key(period) < _period_key(self._period_min):
            self._period_min = period
        if self._period_max is None or _period_key(period) > _period_key(self._period_max):
            self._period_max = period
        if not self._selection.selects(row):
            return
        identity = row.source_identity
        first = self._rows.get(identity)
        if first is None:
            self._rows[identity] = row
        elif self._repeat is None:
            self._repeat = (first.line_number, row.line_number)

    def rows(self) -> tuple[HistoricalSeriesRow, ...]:
        if self._repeat is not None:
            first, repeated = self._repeat
            raise SourceRowIdentityAmbiguousError(
                f"Historical series line {repeated} repeats the source row identity "
                f"of line {first}."
            )
        return tuple(self._rows.values())

    def period_range(self) -> tuple[SourcePeriod, SourcePeriod]:
        if self._period_min is None or self._period_max is None:
            raise _incomplete("missing_combination")
        return self._period_min, self._period_max


def _incomplete(reason: str) -> SourceSliceIncompleteError:
    return SourceSliceIncompleteError(f"The three-period slice is incomplete ({reason}).")


def _require_complete(rows: object, selection: SourceSelection) -> None:
    """Require selected, unique rows whose combinations each carry exactly
    ``REQUIRED_SALDO_CODES``. Together these fix the row count."""
    if type(rows) is not tuple or any(type(row) is not HistoricalSeriesRow for row in rows):
        raise TypeError("rows must be a tuple of HistoricalSeriesRow")
    if not all(selection.selects(row) for row in rows):
        raise ValueError("rows must lie inside the reviewed source selection")
    seen: dict[SourceRowIdentity, HistoricalSeriesRow] = {}
    saldo_by_key: dict[ConceptualKey, set[str]] = {}
    for row in rows:
        identity = row.source_identity
        first = seen.get(identity)
        if first is not None:
            raise SourceRowIdentityAmbiguousError(
                f"Historical series line {row.line_number} repeats the source row identity "
                f"of line {first.line_number}."
            )
        seen[identity] = row
        key = (row.sector, row.idconcepto, row.entidad, row.periodo.raw)
        saldo_by_key.setdefault(key, set()).add(row.saldo)
    for key in selection.conceptual_keys():
        observed = saldo_by_key.get(key)
        if observed is None:
            raise _incomplete("missing_combination")
        if observed != REQUIRED_SALDO_CODES:
            raise _incomplete("missing_saldo")
    for row in rows:
        if row.valor is None:
            raise SourceSliceIncompleteError(
                f"Historical series line {row.line_number} field valor is blank in the "
                "three-period slice."
            )


def _is_sha256(value: object) -> bool:
    return type(value) is str and _SHA256_RE.fullmatch(value) is not None


def _require_artifact_identities(pairs: object) -> None:
    if (
        type(pairs) is not tuple
        or any(
            type(pair) is not tuple
            or len(pair) != 2
            or type(pair[0]) is not str
            or not _is_sha256(pair[1])
            for pair in pairs
        )
    ):
        raise ValueError("artifact_sha256_by_role must pair roles with SHA-256 identities")
    roles = tuple(pair[0] for pair in pairs)
    if roles != tuple(sorted(set(roles))) or not set(roles) >= _REQUIRED_ROLES:
        raise ValueError("artifact_sha256_by_role must cover the required roles in role order")


def _require_catalog_rows(
    rows: object, row_type: type, codes: tuple[str, ...], label: str
) -> None:
    if type(rows) is not tuple or any(type(row) is not row_type for row in rows):
        raise TypeError(f"{label} must be a tuple of {row_type.__name__}")
    expected = tuple((THREE_PERIOD_SELECTION.sector, code) for code in codes)
    if tuple(row.catalog_key for row in rows) != expected:
        raise ValueError(f"{label} must match the reviewed source selection")


@dataclass(frozen=True, slots=True)
class ThreePeriodSlice:
    """Complete reviewed slice of one observed release.

    ``rows`` are the selected historical rows in source encounter order; they
    are not sorted. ``source_period_min`` and ``source_period_max`` are the
    source period tokens observed across every row of the historical member,
    not dates. The parser computes them in its single pass; construction can
    only check that they bound ``rows``. Catalog rows follow selection order,
    and their labels are verbatim source text, not identity.
    """

    release_identity_hash: str
    identity_scheme: str
    artifact_sha256_by_role: tuple[tuple[str, str], ...]
    historical_scan: HistoricalSeriesScan
    concept_catalog_rows: tuple[ConceptCatalogRow, ...]
    institution_catalog_rows: tuple[InstitutionCatalogRow, ...]
    rows: tuple[HistoricalSeriesRow, ...]
    source_period_min: SourcePeriod
    source_period_max: SourcePeriod

    def __post_init__(self) -> None:
        selection = THREE_PERIOD_SELECTION
        if not _is_sha256(self.release_identity_hash):
            raise ValueError("release_identity_hash must be a SHA-256 identity")
        if type(self.identity_scheme) is not str or not self.identity_scheme:
            raise ValueError("identity_scheme must be non-empty text")
        _require_artifact_identities(self.artifact_sha256_by_role)
        if type(self.historical_scan) is not HistoricalSeriesScan:
            raise TypeError("historical_scan must be a HistoricalSeriesScan")
        _require_catalog_rows(
            self.concept_catalog_rows,
            ConceptCatalogRow,
            selection.concepts,
            "concept_catalog_rows",
        )
        _require_catalog_rows(
            self.institution_catalog_rows,
            InstitutionCatalogRow,
            selection.institutions,
            "institution_catalog_rows",
        )
        _require_complete(self.rows, selection)
        if self.historical_scan.data_row_count < len(self.rows):
            raise ValueError("rows exceed the historical scan")
        if type(self.source_period_min) is not SourcePeriod:
            raise TypeError("source_period_min must be a SourcePeriod")
        if type(self.source_period_max) is not SourcePeriod:
            raise TypeError("source_period_max must be a SourcePeriod")
        earliest = _period_key(self.source_period_min)
        latest = _period_key(self.source_period_max)
        if earliest > latest:
            raise ValueError("source_period_min must not follow source_period_max")
        if not all(earliest <= _period_key(row.periodo) <= latest for row in self.rows):
            raise ValueError("source_period_min and source_period_max must bound rows")


def _selected_catalog_rows[RowT](
    index: Mapping[tuple[str, str], RowT], codes: tuple[str, ...], reason: str
) -> tuple[RowT, ...]:
    keys = tuple((THREE_PERIOD_SELECTION.sector, code) for code in codes)
    if any(key not in index for key in keys):
        raise _incomplete(reason)
    return tuple(index[key] for key in keys)


def parse_three_period_slice(release: ObservedRelease) -> ThreePeriodSlice:
    """Return the complete reviewed slice of one observed release.

    All three artifacts come from ``release`` by role. The result exists only
    after ZIP integrity, historical syntax, catalog key integrity, full
    referential closure, selected-identity uniqueness, target catalog presence,
    and the exact combination and ``saldo`` matrix have all passed.
    """
    scratch = _SliceScratch(THREE_PERIOD_SELECTION)
    closure = _historical_catalog_closure(release, scratch.observe)
    rows = scratch.rows()
    concept_rows = _selected_catalog_rows(
        closure.concept_catalog.by_key,
        THREE_PERIOD_SELECTION.concepts,
        "missing_catalog_concept",
    )
    institution_rows = _selected_catalog_rows(
        closure.institution_catalog.by_key,
        THREE_PERIOD_SELECTION.institutions,
        "missing_catalog_institution",
    )
    period_min, period_max = scratch.period_range()
    return ThreePeriodSlice(
        release_identity_hash=release.release_identity_hash,
        identity_scheme=release.discovered.identity_scheme,
        artifact_sha256_by_role=tuple(
            (artifact.artifact_role, artifact.sha256) for artifact in release.artifacts
        ),
        historical_scan=closure.historical_scan,
        concept_catalog_rows=concept_rows,
        institution_catalog_rows=institution_rows,
        rows=rows,
        source_period_min=period_min,
        source_period_max=period_max,
    )
