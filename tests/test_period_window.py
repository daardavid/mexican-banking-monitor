"""Offline unit tests for the CNBV multi-month period window parser."""

from __future__ import annotations

import dataclasses
import json
from hashlib import sha256
from itertools import product

import pytest
from conftest import FIRST_REVIEWED_INSTITUTIONS
from test_cnbv_three_period_slice import (
    ALL_INSTITUTIONS,
    OTHER_CONCEPT,
    SALDOS,
    UNUSED_CONCEPT,
    Row,
    _release,
)

from mx_bank_monitor.ingestion import cnbv_period_window
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    HistoricalCatalogClosure,
    HistoricalSeriesRow,
    SourcePeriod,
)
from mx_bank_monitor.ingestion.cnbv_period_window import (
    WINDOW_CONCEPTS,
    PeriodSlice,
    PeriodWindow,
    parse_period_window,
    period_window,
)
from mx_bank_monitor.ingestion.discovery import (
    ObservedRelease,
    SourceRowIdentityAmbiguousError,
    SourceSliceIncompleteError,
)

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")


WINDOW_ALL_CONCEPTS = (*WINDOW_CONCEPTS, OTHER_CONCEPT, UNUSED_CONCEPT)


def _window_release(
    rows: list[Row],
    *,
    concepts: tuple[str, ...] = WINDOW_ALL_CONCEPTS,
    institutions: tuple[str, ...] = ALL_INSTITUTIONS,
) -> ObservedRelease:
    return _release(rows, concepts=concepts, institutions=institutions)


def _window_rows(
    periods: tuple[str, ...],
    *,
    later_period: str | None = "202607",
) -> list[Row]:
    rows: list[Row] = [
        ("40100999", "040999", "202001", "130", "1.5"),
    ]
    for index, (period, institution, concept, saldo) in enumerate(
        product(periods, FIRST_REVIEWED_INSTITUTIONS, WINDOW_CONCEPTS, SALDOS)
    ):
        rows.append((concept, institution, period, saldo, f"{index + 10}.25"))
    if later_period is not None:
        rows.append(("40100185", "040012", later_period, "130", "99.5"))
    return rows


# period_window rules


def test_period_window_returns_ordered_months_including_year_boundaries() -> None:
    assert period_window("202201", "202201") == ("202201",)
    assert period_window("202604", "202606") == ("202604", "202605", "202606")
    assert period_window("202211", "202302") == ("202211", "202212", "202301", "202302")


@pytest.mark.parametrize(
    ("first", "last"),
    [
        ("202606", "202605"),
        ("202112", "202201"),
        ("200012", "202112"),
        ("202600", "202601"),
        ("202613", "202613"),
        ("202601", "202613"),
        ("2026-04", "2026-06"),
        ("2604", "202606"),
        ("", "202606"),
    ],
)
def test_period_window_rejects_invalid_bounds(first: str, last: str) -> None:
    with pytest.raises(ValueError):
        period_window(first, last)


# parse_period_window


def test_parse_period_window_scans_historical_member_once_and_returns_frozen_slices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    periods = period_window("202603", "202606")
    release = _window_release(_window_rows(periods))

    closure_calls = 0
    original_closure = cnbv_period_window._historical_catalog_closure

    def counting_closure(
        observed: ObservedRelease,
        observe: object,
    ) -> HistoricalCatalogClosure:
        nonlocal closure_calls
        closure_calls += 1
        assert callable(observe)
        return original_closure(observed, observe)

    monkeypatch.setattr(cnbv_period_window, "_historical_catalog_closure", counting_closure)
    window = parse_period_window(release, periods)

    assert closure_calls == 1
    assert type(window) is PeriodWindow
    assert window.release_identity_hash == release.release_identity_hash
    assert window.source_period_min == SourcePeriod.parse("202001")
    assert window.source_period_max == SourcePeriod.parse("202607")
    assert [row.idconcepto for row in window.concept_catalog_rows] == list(WINDOW_CONCEPTS)
    assert [row.entidad for row in window.institution_catalog_rows] == list(
        FIRST_REVIEWED_INSTITUTIONS
    )
    assert [item.period.raw for item in window.slices] == list(periods)

    for period_slice in window.slices:
        assert type(period_slice) is PeriodSlice
        assert len(period_slice.rows) == 70
        assert period_slice.missing == ()
        expected_payload = [
            [
                row.sector,
                row.idconcepto,
                row.entidad,
                row.periodo.raw,
                row.saldo,
                None if row.valor is None else row.valor.raw,
            ]
            for row in sorted(period_slice.rows, key=lambda item: item.source_identity)
        ]
        expected_hash = sha256(
            json.dumps(
                expected_payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        assert period_slice.rows_sha256 == expected_hash

    with pytest.raises(dataclasses.FrozenInstanceError):
        window.slices = ()  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        window.slices[0].missing = ()  # type: ignore[misc]


def test_rows_sha256_ignores_line_numbers_and_source_order() -> None:
    periods = ("202604", "202605")
    base_rows = _window_rows(periods)
    reordered_rows = [
        ("40100999", "040999", "202002", "130", "2.5"),
        ("40100999", "040999", "202003", "130", "3.5"),
        *reversed(base_rows),
    ]

    first = parse_period_window(_window_release(base_rows), periods)
    second = parse_period_window(_window_release(reordered_rows), periods)

    assert [item.rows_sha256 for item in first.slices] == [
        item.rows_sha256 for item in second.slices
    ]
    assert [row.line_number for row in first.slices[0].rows] != [
        row.line_number for row in second.slices[0].rows
    ]


def test_missing_bank_and_blank_value_are_recorded_per_period() -> None:
    periods = ("202604", "202605", "202606")
    rows = _window_rows(periods)
    # Drop all rows for bank 040127 in 202604.
    rows = [row for row in rows if not (row[1] == "040127" and row[2] == "202604")]
    # Make one value blank in 202605.
    blanked: list[Row] = []
    for row in rows:
        if row[:4] == ("40100013", "040058", "202605", "133"):
            blanked.append((row[0], row[1], row[2], row[3], '""'))
        else:
            blanked.append(row)

    window = parse_period_window(_window_release(blanked), periods)
    april, may, june = window.slices

    assert len(april.rows) == 56
    assert april.missing == tuple(
        sorted(("040127", concept, saldo) for concept, saldo in product(WINDOW_CONCEPTS, SALDOS))
    )

    assert len(may.rows) == 70
    blank_rows = [row for row in may.rows if row.valor is None]
    assert len(blank_rows) == 1
    assert isinstance(blank_rows[0], HistoricalSeriesRow)
    assert may.missing == (("040058", "40100013", "133"),)

    # Blank row hash encodes null and differs from both numeric and absent variants.
    absent_may = [row for row in blanked if row[:4] != ("40100013", "040058", "202605", "133")]
    absent_window = parse_period_window(_window_release(absent_may), periods)
    complete_window = parse_period_window(_window_release(_window_rows(periods)), periods)
    assert may.rows_sha256 != absent_window.slices[1].rows_sha256
    assert may.rows_sha256 != complete_window.slices[1].rows_sha256

    assert len(june.rows) == 70
    assert june.missing == ()


def test_repeated_source_identity_fails_whole_window() -> None:
    periods = ("202604", "202605")
    rows = _window_rows(periods)
    target = next(row for row in rows if row[2] == "202605")
    with pytest.raises(SourceRowIdentityAmbiguousError):
        parse_period_window(_window_release([*rows, target]), periods)


def test_missing_target_in_catalog_fails_whole_window() -> None:
    periods = ("202604", "202605")
    rows = [row for row in _window_rows(periods) if row[0] != WINDOW_CONCEPTS[2]]
    concepts = tuple(code for code in WINDOW_ALL_CONCEPTS if code != WINDOW_CONCEPTS[2])
    with pytest.raises(SourceSliceIncompleteError):
        parse_period_window(_window_release(rows, concepts=concepts), periods)

    inst_rows = [row for row in _window_rows(periods) if row[1] != FIRST_REVIEWED_INSTITUTIONS[1]]
    absent = FIRST_REVIEWED_INSTITUTIONS[1]
    institutions = tuple(code for code in ALL_INSTITUTIONS if code != absent)
    with pytest.raises(SourceSliceIncompleteError):
        parse_period_window(_window_release(inst_rows, institutions=institutions), periods)


def test_month_after_the_source_ends_has_every_combination_missing() -> None:
    periods = ("202604", "202605", "202606")
    rows = _window_rows(("202604", "202605"), later_period=None)
    window = parse_period_window(_window_release(rows), periods)
    assert [len(item.missing) for item in window.slices] == [0, 0, 70]


@pytest.mark.parametrize(
    "bad_periods",
    [
        (),
        ("202605", "202604"),
        ("202604", "202604"),
        ("202613",),
    ],
)
def test_parse_period_window_rejects_invalid_period_sequences(
    bad_periods: tuple[str, ...],
) -> None:
    release = _window_release(_window_rows(("202604", "202605")))
    with pytest.raises(ValueError):
        parse_period_window(release, bad_periods)
