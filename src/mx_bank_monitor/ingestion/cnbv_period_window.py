"""One-pass CNBV historical series parser over an ordered window of months."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from hashlib import sha256
from itertools import product
from types import MappingProxyType
from typing import Final

from mx_bank_monitor.ingestion import cnbv_three_period_slice as _slice
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    ConceptCatalogRow,
    HistoricalSeriesRow,
    InstitutionCatalogRow,
    SourcePeriod,
    _historical_catalog_closure,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import (
    REQUIRED_SALDO_CODES,
    THREE_PERIOD_SELECTION,
    SourceSelection,
)
from mx_bank_monitor.ingestion.discovery import (
    ObservedRelease,
    SourceSliceIncompleteError,
)

type MissingCombination = tuple[str, str, str]
type CanonicalSourceRow = tuple[str, str, str, str, str, str | None]

MIN_BACKFILL_PERIOD: Final = "202201"
_MIN_PERIOD_KEY: Final = (2022, 1)
_BANK_CODE_LENGTH: Final = 6

AGGREGATE_INSTITUTIONS: Final[tuple[str, ...]] = ("5",)
WINDOW_SECTOR: Final = THREE_PERIOD_SELECTION.sector
# Every bank with figures in the source since MIN_BACKFILL_PERIOD, not only the first reviewed ones.
_OTHER_BANKS: Final[tuple[str, ...]] = (
    "040002", "040014", "040021", "040030", "040036", "040042", "040044", "040059",
    "040060", "040062", "040103", "040106", "040108", "040110", "040112", "040113",
    "040124", "040126", "040128", "040129", "040130", "040132", "040133", "040136",
    "040137", "040138", "040139", "040140", "040141", "040143", "040145", "040147",
    "040148", "040149", "040150", "040151", "040152", "040154", "040155", "040156",
    "040157", "040158", "040159", "040160", "040162", "040164", "040165", "040167",
    "040169", "040170", "040171", "040638",
)
WINDOW_INSTITUTIONS: Final[tuple[str, ...]] = (
    *THREE_PERIOD_SELECTION.institutions,
    *AGGREGATE_INSTITUTIONS,
    *_OTHER_BANKS,
)
WINDOW_CONCEPTS: Final[tuple[str, ...]] = (
    *THREE_PERIOD_SELECTION.concepts,
    "40100224",
    "40100341",
    "40100001",
    "40100002",
)

# Months in which a bank reports, when they do not span the whole window. They repeat the
# registration dates of config/institutions.yml, and a test keeps both equal. A bank that stops
# after its registration was published gets its last month only here, because a published
# registration cannot be closed (ADR 0016). Outside its months a bank is not expected; inside them
# an absent bank is a gap that blocks the month.
FIRST_PERIOD_BY_INSTITUTION: Final[Mapping[str, str]] = MappingProxyType(
    {
        "040165": "202401",
        "040167": "202502",
        "040169": "202411",
        "040170": "202511",
        "040171": "202603",
        "040638": "202608",
    }
)
LAST_PERIOD_BY_INSTITUTION: Final[Mapping[str, str]] = MappingProxyType(
    {
        "040103": "202306",
        "040143": "202508",
    }
)
# Reviewed gap (ADR 0016): in these months CNBV prints no loans or deposits row for this bank.
_UNPUBLISHED_INSTITUTION: Final = "040124"
_UNPUBLISHED_CONCEPTS: Final[tuple[str, ...]] = WINDOW_CONCEPTS[:2] + WINDOW_CONCEPTS[3:5]
_UNPUBLISHED_PERIODS: Final[tuple[str, str]] = ("202201", "202207")


def _parse_window_bound(raw: str, label: str) -> SourcePeriod:
    if type(raw) is not str:
        raise ValueError(f"{label} period must be a YYYYMM string")
    return SourcePeriod.parse(raw)


def period_window(first: str, last: str) -> tuple[str, ...]:
    """Return every YYYYMM month from ``first`` through ``last`` inclusive."""
    start = _parse_window_bound(first, "first")
    end = _parse_window_bound(last, "last")
    if _slice._period_key(start) < _MIN_PERIOD_KEY:
        raise ValueError(f"first period must be {MIN_BACKFILL_PERIOD} or later")
    if _slice._period_key(start) > _slice._period_key(end):
        raise ValueError("first period must not follow last period")
    months: list[str] = []
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        months.append(f"{year:04d}{month:02d}")
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return tuple(months)


def validate_periods(periods: Sequence[str]) -> tuple[SourcePeriod, ...]:
    """Validate an ordered sequence of unique YYYYMM period strings."""
    if isinstance(periods, str):
        raise TypeError("periods must be a sequence of YYYYMM strings")
    if not periods:
        raise ValueError("periods must not be empty")
    parsed: list[SourcePeriod] = []
    for raw in periods:
        current = _parse_window_bound(raw, "window")
        if _slice._period_key(current) < _MIN_PERIOD_KEY:
            raise ValueError(f"periods must be {MIN_BACKFILL_PERIOD} or later")
        if parsed and _slice._period_key(current) <= _slice._period_key(parsed[-1]):
            raise ValueError("periods must be unique and in ascending order")
        parsed.append(current)
    return tuple(parsed)


def canonical_rows_sha256(rows: Iterable[CanonicalSourceRow]) -> str:
    """Hash canonical CNBV source rows ordered by five-field source identity."""
    payload = [
        [sector, idconcepto, entidad, periodo, saldo, raw_value]
        for sector, idconcepto, entidad, periodo, saldo, raw_value in sorted(
            rows,
            key=lambda item: (item[:5], item[5] is not None, "" if item[5] is None else item[5]),
        )
    ]
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def canonical_value_text(value: Decimal) -> str:
    """Write one amount the same way however the source printed it."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in {"-0", ""} else text


def _rows_sha256(rows: Sequence[HistoricalSeriesRow]) -> str:
    return canonical_rows_sha256(
        (
            row.sector,
            row.idconcepto,
            row.entidad,
            row.periodo.raw,
            row.saldo,
            None if row.valor is None else row.valor.raw,
        )
        for row in rows
    )


def _is_expected(entidad: str, idconcepto: str, period: str) -> bool:
    if period < FIRST_PERIOD_BY_INSTITUTION.get(entidad, period):
        return False
    if period > LAST_PERIOD_BY_INSTITUTION.get(entidad, period):
        return False
    first, last = _UNPUBLISHED_PERIODS
    return not (
        entidad == _UNPUBLISHED_INSTITUTION
        and idconcepto in _UNPUBLISHED_CONCEPTS
        and first <= period <= last
    )


def expected_combinations(period: str) -> tuple[MissingCombination, ...]:
    """Return every bank, concept, and ``saldo`` that a complete month must hold."""
    SourcePeriod.parse(period)
    return tuple(
        sorted(
            (entidad, idconcepto, saldo)
            for entidad, idconcepto, saldo in product(
                WINDOW_INSTITUTIONS, WINDOW_CONCEPTS, REQUIRED_SALDO_CODES
            )
            if _is_expected(entidad, idconcepto, period)
        )
    )


def _missing_combinations(
    rows: Sequence[HistoricalSeriesRow],
    period: str,
) -> tuple[MissingCombination, ...]:
    present = {
        (row.entidad, row.idconcepto, row.saldo)
        for row in rows
        if row.valor is not None
    }
    # A blank value blocks the month even where no row is expected: the source is then ambiguous.
    blank = {
        (row.entidad, row.idconcepto, row.saldo) for row in rows if row.valor is None
    }
    absent = {combo for combo in expected_combinations(period) if combo not in present}
    return tuple(sorted(absent | blank))


class _UnregisteredBanks:
    """Bank codes that carry target values in the window but have no reviewed definition."""

    __slots__ = ("_codes_by_period", "_known", "_selection")

    def __init__(self, selection: SourceSelection) -> None:
        self._known = frozenset(selection.institutions)
        self._selection = selection
        self._codes_by_period: dict[str, set[str]] = {code: set() for code in selection.periods}

    def observe(self, row: HistoricalSeriesRow) -> None:
        # Bank codes have six digits; shorter codes are system and group aggregates (ADR 0011).
        if (
            row.idconcepto in self._selection.concepts
            and row.valor is not None
            and len(row.entidad) == _BANK_CODE_LENGTH
            and row.entidad not in self._known
            and row.periodo.raw in self._codes_by_period
            and row.sector == self._selection.sector
        ):
            self._codes_by_period[row.periodo.raw].add(row.entidad)

    def codes(self, period: str) -> tuple[str, ...]:
        return tuple(sorted(self._codes_by_period[period]))


@dataclass(frozen=True, slots=True)
class PeriodSlice:
    """Selected historical rows and completeness summary for one month."""

    period: SourcePeriod
    rows: tuple[HistoricalSeriesRow, ...]
    missing: tuple[MissingCombination, ...]
    rows_sha256: str
    unregistered: tuple[str, ...] = field(default=())

    def __post_init__(self) -> None:
        if type(self.period) is not SourcePeriod:
            raise TypeError("period must be a SourcePeriod")
        if type(self.rows) is not tuple or any(
            type(row) is not HistoricalSeriesRow for row in self.rows
        ):
            raise TypeError("rows must be a tuple of HistoricalSeriesRow")
        if any(row.periodo != self.period for row in self.rows):
            raise ValueError("every row must belong to period")
        if type(self.missing) is not tuple or tuple(sorted(set(self.missing))) != self.missing:
            raise ValueError("missing must be a sorted tuple of unique combinations")
        if not _slice._is_sha256(self.rows_sha256):
            raise ValueError("rows_sha256 must be a SHA-256 hex digest")
        if (
            type(self.unregistered) is not tuple
            or tuple(sorted(set(self.unregistered))) != self.unregistered
        ):
            raise ValueError("unregistered must be a sorted tuple of unique bank codes")

    @property
    def values_sha256(self) -> str:
        """Hash the amounts and not their text, to tell a new format from a new value."""
        return canonical_rows_sha256(
            (
                row.sector,
                row.idconcepto,
                row.entidad,
                row.periodo.raw,
                row.saldo,
                None if row.valor is None else canonical_value_text(row.valor.value),
            )
            for row in self.rows
        )


@dataclass(frozen=True, slots=True)
class PeriodWindow:
    """One-pass historical parse over an ordered window of CNBV periods."""

    release_identity_hash: str
    concept_catalog_rows: tuple[ConceptCatalogRow, ...]
    institution_catalog_rows: tuple[InstitutionCatalogRow, ...]
    source_period_min: SourcePeriod
    source_period_max: SourcePeriod
    slices: tuple[PeriodSlice, ...]

    def __post_init__(self) -> None:
        if not _slice._is_sha256(self.release_identity_hash):
            raise ValueError("release_identity_hash must be a SHA-256 identity")
        _slice._require_catalog_rows(
            self.concept_catalog_rows,
            ConceptCatalogRow,
            WINDOW_CONCEPTS,
            "concept_catalog_rows",
        )
        _slice._require_catalog_rows(
            self.institution_catalog_rows,
            InstitutionCatalogRow,
            WINDOW_INSTITUTIONS,
            "institution_catalog_rows",
        )
        if type(self.source_period_min) is not SourcePeriod:
            raise TypeError("source_period_min must be a SourcePeriod")
        if type(self.source_period_max) is not SourcePeriod:
            raise TypeError("source_period_max must be a SourcePeriod")
        if _slice._period_key(self.source_period_min) > _slice._period_key(
            self.source_period_max
        ):
            raise ValueError("source_period_min must not follow source_period_max")
        if (
            type(self.slices) is not tuple
            or not self.slices
            or any(type(item) is not PeriodSlice for item in self.slices)
        ):
            raise TypeError("slices must be a non-empty tuple of PeriodSlice")


def _window_catalog_rows[RowT](
    index: Mapping[tuple[str, str], RowT],
    codes: tuple[str, ...],
    reason: str,
) -> tuple[RowT, ...]:
    keys = tuple((WINDOW_SECTOR, code) for code in codes)
    if any(key not in index for key in keys):
        raise SourceSliceIncompleteError(f"The period window is incomplete ({reason}).")
    return tuple(index[key] for key in keys)


def _build_period_slice(
    period: SourcePeriod,
    rows: tuple[HistoricalSeriesRow, ...],
    unregistered: tuple[str, ...],
) -> PeriodSlice:
    return PeriodSlice(
        period=period,
        rows=rows,
        missing=_missing_combinations(rows, period.raw),
        rows_sha256=_rows_sha256(rows),
        unregistered=unregistered,
    )


def parse_period_window(
    release: ObservedRelease,
    periods: Sequence[str],
) -> PeriodWindow:
    """Parse one observed CNBV release into ordered per-month slices in one pass."""
    parsed_periods = validate_periods(periods)
    period_codes = tuple(item.raw for item in parsed_periods)
    selection = SourceSelection(
        sector=WINDOW_SECTOR,
        institutions=WINDOW_INSTITUTIONS,
        concepts=WINDOW_CONCEPTS,
        periods=period_codes,
    )
    scratch = _slice._SliceScratch(selection)
    unregistered = _UnregisteredBanks(selection)

    def observe(row: HistoricalSeriesRow) -> None:
        scratch.observe(row)
        unregistered.observe(row)

    closure = _historical_catalog_closure(release, observe)
    rows = scratch.rows()
    concept_rows = _window_catalog_rows(
        closure.concept_catalog.by_key,
        selection.concepts,
        "missing_catalog_concept",
    )
    institution_rows = _window_catalog_rows(
        closure.institution_catalog.by_key,
        selection.institutions,
        "missing_catalog_institution",
    )
    period_min, period_max = scratch.period_range()
    rows_by_period: dict[str, list[HistoricalSeriesRow]] = {code: [] for code in period_codes}
    for row in rows:
        rows_by_period[row.periodo.raw].append(row)
    slices = tuple(
        _build_period_slice(
            period, tuple(rows_by_period[period.raw]), unregistered.codes(period.raw)
        )
        for period in parsed_periods
    )
    return PeriodWindow(
        release_identity_hash=release.release_identity_hash,
        concept_catalog_rows=concept_rows,
        institution_catalog_rows=institution_rows,
        source_period_min=period_min,
        source_period_max=period_max,
        slices=slices,
    )
