"""Unit and integration tests for the complete CNBV bank window."""

from __future__ import annotations

import calendar
from collections.abc import Callable, Sequence
from datetime import date
from itertools import product
from pathlib import Path

import psycopg
import pytest
from conftest import FIRST_REVIEWED_INSTITUTIONS, first_reviewed_bundle
from test_backfill import _synthetic_concept_catalog_csv
from test_regulatory_slice import (
    CONFIG_DIR,
    GIT_SHA,
    _build_outcome,
    _publish,
    _scalar,
)

from mx_bank_monitor.config.loader import load_config_bundle
from mx_bank_monitor.config.models import AliasType, ConfigBundle, SourceDefinition
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_historical_series import SourcePeriod
from mx_bank_monitor.ingestion.cnbv_period_window import (
    FIRST_PERIOD_BY_INSTITUTION,
    LAST_PERIOD_BY_INSTITUTION,
    WINDOW_CONCEPTS,
    WINDOW_INSTITUTIONS,
    expected_combinations,
    parse_period_window,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import REQUIRED_SALDO_CODES
from mx_bank_monitor.persistence.backfill import run_backfill
from mx_bank_monitor.persistence.backfill_report import build_backfill_report

_WINDOW_START = date(2022, 1, 1)
_FIRST_LATER_ENDING = date(2026, 9, 30)


def _full_bundle_and_source() -> tuple[ConfigBundle, SourceDefinition]:
    bundle = load_config_bundle(CONFIG_DIR)
    source = next(item for item in bundle.sources.sources if item.code == "cnbv_portfolio")
    return bundle, source


def _month_first_day(period: str) -> date:
    parsed = SourcePeriod.parse(period)
    return date(parsed.year, parsed.month, 1)


def _month_last_day(period: str) -> date:
    parsed = SourcePeriod.parse(period)
    last_day = calendar.monthrange(parsed.year, parsed.month)[1]
    return date(parsed.year, parsed.month, last_day)


def _next_period(period: str) -> str:
    parsed = SourcePeriod.parse(period)
    if parsed.month == 12:
        return f"{parsed.year + 1:04d}01"
    return f"{parsed.year:04d}{parsed.month + 1:02d}"


def _institution_catalog_csv(
    bundle: ConfigBundle,
    *,
    extra_codes: Sequence[str] = (),
) -> bytes:
    header = '"sector","entidad","nombre_entidad","grupo","nombre_grupo","orden"'
    lines = [header]
    order = 1
    for institution in bundle.institutions.institutions:
        code = institution.registrations[0].registration_code
        label = next(
            alias.value
            for alias in institution.aliases
            if alias.alias_type is AliasType.SOURCE_LABEL
            and alias.source_code == "cnbv_portfolio"
        )
        lines.append(f'40,"{code}","{label}",7,"Grupo",{order}')
        order += 1
    for code in extra_codes:
        lines.append(f'40,"{code}","Extra {code}",7,"Grupo",{order}')
        order += 1
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")


def _historical_csv(
    periods: Sequence[str],
    *,
    drop: Callable[[str, str, str, str], bool] | None = None,
    blank: set[tuple[str, str, str, str]] | None = None,
    extra_rows: Sequence[str] = (),
    later_period: str | None = None,
) -> bytes:
    header = '"sector","idconcepto","entidad","periodo","saldo","valor"'
    lines = [header]
    blanked = blank or set()
    index = 0
    for period in periods:
        for entidad, idconcepto, saldo in expected_combinations(period):
            if drop is not None and drop(period, entidad, idconcepto, saldo):
                continue
            key = (period, entidad, idconcepto, saldo)
            valor = '""' if key in blanked else f"{100000 + index * 13}.25"
            lines.append(f'40,{idconcepto},"{entidad}","{period}",{saldo},{valor}')
            index += 1
    lines.extend(extra_rows)
    distractor_period = _next_period(max(periods)) if later_period is None else later_period
    lines.append(f'40,40200001,"040002","{distractor_period}",130,1143122555593.45')
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def test_window_institutions_and_bounds_match_yaml_config() -> None:
    bundle, _ = _full_bundle_and_source()
    registrations = [
        registration
        for institution in bundle.institutions.institutions
        for registration in institution.registrations
    ]
    yaml_codes = [registration.registration_code for registration in registrations]

    assert len(yaml_codes) == len(set(yaml_codes))
    assert len(WINDOW_INSTITUTIONS) == len(set(WINDOW_INSTITUTIONS))
    assert set(yaml_codes) == set(WINDOW_INSTITUTIONS)

    yaml_valid_to = {
        registration.registration_code: registration.valid_to
        for registration in registrations
        if registration.valid_to is not None
    }
    reader_valid_to = {
        code: _month_last_day(period)
        for code, period in LAST_PERIOD_BY_INSTITUTION.items()
    }
    assert yaml_valid_to.items() <= reader_valid_to.items()
    # A published registration cannot be closed, so a later ending exists only in the reader.
    assert all(
        last_day >= _FIRST_LATER_ENDING
        for code, last_day in reader_valid_to.items()
        if code not in yaml_valid_to
    )

    yaml_late_starts = {
        registration.registration_code: registration.valid_from
        for registration in registrations
        if registration.valid_from > _WINDOW_START
    }
    assert yaml_late_starts == {
        code: _month_first_day(period)
        for code, period in FIRST_PERIOD_BY_INSTITUTION.items()
    }


def test_expected_combinations_reflects_intervals_citi_gap_and_validation() -> None:
    assert "040638" not in {entidad for entidad, _, _ in expected_combinations("202607")}
    assert "040638" in {entidad for entidad, _, _ in expected_combinations("202608")}

    assert "040143" in {entidad for entidad, _, _ in expected_combinations("202508")}
    assert "040143" not in {entidad for entidad, _, _ in expected_combinations("202509")}

    assert "040103" in {entidad for entidad, _, _ in expected_combinations("202306")}
    assert "040103" not in {entidad for entidad, _, _ in expected_combinations("202307")}

    citi_202207 = [
        combo for combo in expected_combinations("202207") if combo[0] == "040124"
    ]
    assert citi_202207 == [
        ("040124", concept, saldo)
        for concept in ("40100001", "40100002", "40100013")
        for saldo in ("130", "133")
    ]

    citi_202208 = [
        combo for combo in expected_combinations("202208") if combo[0] == "040124"
    ]
    assert citi_202208 == sorted(
        ("040124", concept, saldo)
        for concept, saldo in product(WINDOW_CONCEPTS, REQUIRED_SALDO_CODES)
    )

    with pytest.raises(ValueError):
        expected_combinations("202613")


def test_parse_period_window_complete_and_single_dropped_bank() -> None:
    bundle, source = _full_bundle_and_source()
    catalog_csv = _institution_catalog_csv(bundle)
    periods = ("202306", "202307")

    complete_outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(periods),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=catalog_csv,
    )
    assert complete_outcome.release is not None
    complete_window = parse_period_window(complete_outcome.release, periods)
    assert [item.missing for item in complete_window.slices] == [(), ()]

    dropped_csv = _historical_csv(
        periods,
        drop=lambda period, entidad, _concept, _saldo: (
            period == "202306" and entidad == "040012"
        ),
    )
    dropped_outcome = _build_outcome(
        source,
        historical_csv=dropped_csv,
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=catalog_csv,
    )
    assert dropped_outcome.release is not None
    dropped_window = parse_period_window(dropped_outcome.release, periods)

    expected_missing = tuple(
        sorted(
            ("040012", concept, saldo)
            for concept, saldo in product(WINDOW_CONCEPTS, REQUIRED_SALDO_CODES)
        )
    )
    assert len(expected_missing) == 14
    assert dropped_window.slices[0].missing == expected_missing
    assert dropped_window.slices[1].missing == ()


def test_parse_period_window_flags_blank_value_on_unexpected_citi_row() -> None:
    bundle, source = _full_bundle_and_source()
    catalog_csv = _institution_catalog_csv(bundle)
    periods = ("202207",)

    assert ("040124", "40100185", "130") not in expected_combinations("202207")

    outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            periods,
            extra_rows=('40,40100185,"040124","202207",130,""',),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=catalog_csv,
    )
    assert outcome.release is not None
    parsed = parse_period_window(outcome.release, periods)
    assert parsed.slices[0].missing == (("040124", "40100185", "130"),)


def test_parse_period_window_reports_only_active_unknown_six_digit_banks() -> None:
    bundle, source = _full_bundle_and_source()
    catalog_csv = _institution_catalog_csv(bundle, extra_codes=("040999", "59"))
    periods = ("202306", "202307")

    active_outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            periods,
            extra_rows=(
                '40,40100185,"040999","202306",130,5000.25',
                '40,40100185,"59","202306",130,5000.25',
                '40,40100185,"59","202307",130,5000.25',
            ),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=catalog_csv,
    )
    assert active_outcome.release is not None
    active_window = parse_period_window(active_outcome.release, periods)
    assert [item.unregistered for item in active_window.slices] == [("040999",), ()]
    assert [item.missing for item in active_window.slices] == [(), ()]

    blank_outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            ("202306",),
            extra_rows=('40,40100185,"040999","202306",130,""',),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=catalog_csv,
    )
    assert blank_outcome.release is not None
    blank_window = parse_period_window(blank_outcome.release, ("202306",))
    assert blank_window.slices[0].unregistered == ()
    assert blank_window.slices[0].missing == ()

    distractor_outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            ("202306",),
            extra_rows=('40,40200001,"040999","202306",130,5000.25',),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=catalog_csv,
    )
    assert distractor_outcome.release is not None
    distractor_window = parse_period_window(distractor_outcome.release, ("202306",))
    assert distractor_window.slices[0].unregistered == ()
    assert distractor_window.slices[0].missing == ()


def test_backfill_full_bundle_loads_expected_facts_and_reports_ready(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _full_bundle_and_source()
    periods = ("202306", "202307")
    expected_counts = [len(expected_combinations(period)) for period in periods]
    outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(periods),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=_institution_catalog_csv(bundle),
    )
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=periods,
            resume=True,
        )
        quality = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=periods,
        )

    assert [item.status for item in report.periods] == ["succeeded", "succeeded"]
    assert report.facts_inserted == sum(expected_counts)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == sum(
        expected_counts
    )
    amex_after_june = _scalar(
        migrated_database_url,
        """
        select count(*)
        from reported.reported_facts as f
        join registry.regulatory_registrations as reg
          using (regulatory_registration_id)
        where reg.registration_code = '040103'
          and f.period_end > date '2023-06-30'
        """,
    )
    assert amex_after_june == 0

    assert quality.ready is True
    assert [item.expected_count for item in quality.periods] == expected_counts
    assert [item.observed_count for item in quality.periods] == expected_counts
    assert [item.publishable_count for item in quality.periods] == expected_counts


def test_backfill_quarantines_month_with_bank_after_registration_ended(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _full_bundle_and_source()
    periods = ("202306", "202307")
    outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            periods,
            extra_rows=('40,40100185,"040103","202307",130,5000.25',),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=_institution_catalog_csv(bundle),
    )
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=periods,
            resume=True,
        )

    assert [item.status for item in report.periods] == ["succeeded", "quarantined"]
    assert report.periods[0].facts_inserted == len(expected_combinations("202306"))
    assert report.periods[1].error_code == "registration_unresolved"
    assert report.periods[1].facts_inserted == 0
    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from reported.reported_facts where period_end = date '2023-07-31'",
        )
        == 0
    )
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == len(
        expected_combinations("202306")
    )


def test_backfill_records_unregistered_bank_note_and_preserves_on_resume(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _full_bundle_and_source()
    periods = ("202306", "202307")
    outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            periods,
            extra_rows=('40,40100185,"040999","202307",130,5000.25',),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=_institution_catalog_csv(bundle, extra_codes=("040999",)),
    )
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=periods,
            resume=True,
        )
        quality = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=periods,
        )
        second = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=periods,
            resume=True,
        )

    assert [item.status for item in first.periods] == ["succeeded", "succeeded"]
    assert [item.unregistered for item in first.periods] == [(), ("040999",)]

    assert quality.ready is True
    assert [item.notes for item in quality.periods] == [(), ("unregistered_040999",)]

    assert [item.status for item in second.periods] == ["skipped", "skipped"]
    assert [item.unregistered for item in second.periods] == [(), ("040999",)]


def test_quarantined_month_still_shows_its_unregistered_bank(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _full_bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_historical_csv(
            ("202306",),
            drop=lambda _period, entidad, _concept, _saldo: entidad == "040012",
            extra_rows=('40,40100185,"040999","202306",130,5000.25',),
        ),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=_institution_catalog_csv(bundle, extra_codes=("040999",)),
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = run_backfill(
            connection,
            outcome,
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=("202306",),
            resume=True,
        )
        quality = build_backfill_report(
            connection, source_code="cnbv_portfolio", periods=("202306",)
        )

    assert [item.status for item in report.periods] == ["quarantined"]
    assert report.periods[0].unregistered == ("040999",)
    assert quality.ready is False
    assert quality.periods[0].notes == ("unregistered_040999",)


def test_every_bank_loads_over_a_month_that_held_only_the_first_banks(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _full_bundle_and_source()
    period = "202306"
    outcome = _build_outcome(
        source,
        historical_csv=_historical_csv((period,)),
        concept_csv=_synthetic_concept_catalog_csv(),
        institution_csv=_institution_catalog_csv(bundle),
    )
    store = LocalArtifactStore(tmp_path)
    first_count = sum(
        entidad in FIRST_REVIEWED_INSTITUTIONS
        for entidad, _concept, _saldo in expected_combinations(period)
    )
    full_count = len(expected_combinations(period))

    with psycopg.connect(migrated_database_url) as connection:
        with pytest.MonkeyPatch.context() as patch:
            for module in ("ingestion.cnbv_period_window", "persistence.backfill_report"):
                patch.setattr(
                    f"mx_bank_monitor.{module}.WINDOW_INSTITUTIONS", FIRST_REVIEWED_INSTITUTIONS
                )
            _publish(connection, first_reviewed_bundle(bundle))
            before = run_backfill(
                connection, outcome, store, source=source, git_sha=GIT_SHA, periods=(period,)
            )
        _publish(connection, bundle)
        after = run_backfill(
            connection, outcome, store, source=source, git_sha=GIT_SHA, periods=(period,)
        )
        again = run_backfill(
            connection, outcome, store, source=source, git_sha=GIT_SHA, periods=(period,)
        )
        quality = build_backfill_report(
            connection, source_code="cnbv_portfolio", periods=(period,)
        )

    assert before.facts_inserted == first_count < full_count
    assert (after.facts_inserted, after.facts_unchanged) == (full_count - first_count, first_count)
    assert [item.status for item in again.periods] == ["skipped"]
    assert quality.ready is True
    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from reported.reported_facts "
            "where predecessor_reported_fact_id is not null",
        )
        == 0
    )
