"""Integration and CLI tests for the resumable CNBV backfill runner."""

from __future__ import annotations

import contextlib
import dataclasses
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from functools import cache
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import ANY
from uuid import UUID, uuid4

import psycopg
import pytest
from conftest import FIRST_REVIEWED_INSTITUTIONS
from test_regulatory_slice import (
    FIXTURE_DIR,
    GIT_SHA,
    OBSERVED_AT,
    _build_outcome,
    _bundle_and_source,
    _edited_bundle,
    _item,
    _publish,
    _rows,
    _scalar,
)
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_historical_series import SourceNumber
from mx_bank_monitor.ingestion.cnbv_period_window import (
    WINDOW_CONCEPTS,
    PeriodWindow,
    parse_period_window,
    period_window,
)
from mx_bank_monitor.ingestion.cnbv_portfolio import ObservationOutcome
from mx_bank_monitor.ingestion.discovery import ObservedRelease
from mx_bank_monitor.persistence import backfill, regulatory_slice
from mx_bank_monitor.persistence.backfill import (
    PARSER_KEY,
    PARSER_VERSION,
    BackfillPeriodReport,
    BackfillReport,
    run_backfill,
)
from mx_bank_monitor.persistence.quality_issues import list_open_issues
from mx_bank_monitor.persistence.regulatory_slice import (
    POLICY_KEY,
    POLICY_VERSION,
    RegulatorySliceError,
    SliceRunReport,
    ingest_regulatory_slice,
)
from mx_bank_monitor.settings import Settings

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

runner = CliRunner()
FOUR_PERIODS = period_window("202603", "202606")
SALDOS = ("130", "133")


def _synthetic_concept_catalog_csv() -> bytes:
    base = (FIXTURE_DIR / "cat_conceptos_40.fixture.csv").read_bytes()
    extra = (
        '40,1,40100224,"Cartera de crédito con riesgo de crédito etapa 1 + 2",3,0,19\r\n'
        '40,1,40100341,"Cartera de crédito con riesgo de crédito etapa 3",3,0,20\r\n'
        '40,1,40100002,"Capital contable",1,0,300\r\n'
    ).encode()
    return base + extra


def _synthetic_historical_csv(
    periods: Sequence[str],
    *,
    later_period: str | None = "202607",
    omit_bank: set[tuple[str, str]] | None = None,
    blank: set[tuple[str, str, str, str]] | None = None,
    overrides: dict[tuple[str, str, str, str], str] | None = None,
    distractor_value: str = "404155539381.0",
) -> bytes:
    header = '"sector","idconcepto","entidad","periodo","saldo","valor"'
    lines = [header, f'40,40100001,"040002","200012",130,{distractor_value}']
    omitted = omit_bank or set()
    blanked = blank or set()
    replaced = overrides or {}
    for index, (period, entidad, idconcepto, saldo) in enumerate(
        product(
            periods,
            FIRST_REVIEWED_INSTITUTIONS,
            WINDOW_CONCEPTS,
            SALDOS,
        )
    ):
        if (period, entidad) in omitted:
            continue
        key = (period, entidad, idconcepto, saldo)
        if key in blanked:
            valor = '""'
        elif key in replaced:
            valor = replaced[key]
        else:
            valor = f"{100000 + index * 13}.25"
        lines.append(f'40,{idconcepto},"{entidad}","{period}",{saldo},{valor}')
    if later_period is not None:
        lines.append(f'40,40100001,"040002","{later_period}",130,1143122555593.45')
    return ("\r\n".join(lines) + "\r\n").encode("ascii")


def _table_counts(database_url: str, tables: Sequence[str]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in tables:
        value = _scalar(database_url, f"select count(*) from {table}")
        assert type(value) is int
        counts[table] = value
    return counts


def _fact_snapshot(database_url: str) -> list[tuple[object, ...]]:
    return _rows(
        database_url,
        """
        select
            reg.registration_code,
            rc.external_code,
            rs.scope_code,
            f.period_kind,
            f.period_start,
            f.period_end,
            f.raw_value,
            f.parsed_value,
            rd.decision
        from reported.reported_facts as f
        join registry.regulatory_registrations as reg
          using (regulatory_registration_id)
        join registry.regulatory_concepts as rc
          using (regulatory_concept_id)
        join registry.reporting_scopes as rs
          using (reporting_scope_id)
        left join audit.effective_review_decisions as rd
          using (reported_fact_id)
        order by f.period_end, reg.registration_code, rc.external_code, rs.scope_code
        """,
    )


def test_full_backfill_creates_audited_window_and_monthly_runs(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    assert outcome.release is not None
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )

    assert report.release_identity_hash == outcome.release.release_identity_hash
    assert len(report.periods) == 4
    assert [item.period for item in report.periods] == list(FOUR_PERIODS)
    assert all(item.status == "succeeded" for item in report.periods)
    assert all(item.row_count == 70 for item in report.periods)
    assert all(item.missing_count == 0 and item.error_code is None for item in report.periods)
    assert report.succeeded_count == 4
    assert report.no_change_count == 0
    assert report.skipped_count == 0
    assert report.quarantined_periods == ()
    assert (
        report.facts_inserted,
        report.facts_accepted,
        report.facts_pending,
        report.facts_unchanged,
    ) == (280, 280, 0, 0)

    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 280
    assert _scalar(migrated_database_url, "select count(*) from audit.quality_issues") == 0
    assert _rows(
        migrated_database_url,
        """
        select distinct
            decision,
            actor_kind,
            policy_implementation_key,
            policy_implementation_version,
            policy_git_sha
        from audit.review_decisions
        """,
    ) == [("ACCEPT", "SYSTEM_POLICY", POLICY_KEY, POLICY_VERSION, GIT_SHA)]

    window_row = _rows(
        migrated_database_url,
        """
        select
            trigger_kind,
            parser_implementation_key,
            parser_implementation_version,
            status,
            parameters,
            artifacts_new_count,
            artifacts_reused_count,
            restart_of_ingestion_run_id
        from audit.ingestion_runs
        where ingestion_run_id = %s
        """,
        (report.window_ingestion_run_id,),
    )
    assert window_row == [
        (
            "backfill",
            PARSER_KEY,
            PARSER_VERSION,
            "succeeded",
            {"kind": "backfill_window", "first_period": "202603", "last_period": "202606"},
            3,
            0,
            None,
        )
    ]

    for item in report.periods:
        month_row = _rows(
            migrated_database_url,
            """
            select
                trigger_kind,
                parser_implementation_key,
                parser_implementation_version,
                status,
                parameters,
                artifacts_new_count,
                artifacts_reused_count,
                restart_of_ingestion_run_id
            from audit.ingestion_runs
            where ingestion_run_id = %s
            """,
            (item.ingestion_run_id,),
        )
        assert month_row == [
            (
                "backfill",
                PARSER_KEY,
                PARSER_VERSION,
                "succeeded",
                {
                    "kind": "backfill_period",
                    "window_ingestion_run_id": str(report.window_ingestion_run_id),
                    "period": item.period,
                    "row_count": 70,
                    "rows_sha256": item.rows_sha256,
                    "values_sha256": ANY,
                },
                0,
                3,
                None,
            )
        ]


def test_rerun_without_resume_adds_no_fact_decision_or_issue(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    store = LocalArtifactStore(tmp_path)
    stable_tables = (
        "evidence.source_releases",
        "evidence.source_artifacts",
        "reported.reported_facts",
        "audit.review_decisions",
        "audit.quality_issues",
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = run_backfill(
            connection, outcome, store, source=source, git_sha=GIT_SHA, periods=FOUR_PERIODS
        )
        before = _table_counts(migrated_database_url, stable_tables)

        second = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=False,
        )

    assert _table_counts(migrated_database_url, stable_tables) == before
    assert second.no_change_count == 4
    assert second.skipped_count == 0
    assert (
        second.facts_inserted,
        second.facts_accepted,
        second.facts_pending,
        second.facts_unchanged,
    ) == (0, 0, 0, 280)
    assert second.window_ingestion_run_id != first.window_ingestion_run_id
    assert _scalar(
        migrated_database_url,
        "select status from audit.ingestion_runs where ingestion_run_id = %s",
        (second.window_ingestion_run_id,),
    ) == "no_change"
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 10


def test_resume_skips_every_finished_month(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = run_backfill(
            connection, outcome, store, source=source, git_sha=GIT_SHA, periods=FOUR_PERIODS
        )
        second = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )

    assert second.skipped_count == 4
    assert second.succeeded_count == 0
    assert second.no_change_count == 0
    assert [item.status for item in second.periods] == ["skipped"] * 4
    assert [item.ingestion_run_id for item in second.periods] == [
        item.ingestion_run_id for item in first.periods
    ]
    assert (
        second.facts_inserted,
        second.facts_accepted,
        second.facts_pending,
        second.facts_unchanged,
    ) == (0, 0, 0, 0)
    # 5 runs from the first backfill + 1 window run from the resumed backfill (no new month runs).
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 6
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280


def test_interrupted_at_third_month_resumes_with_identical_facts(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    store = LocalArtifactStore(tmp_path)

    original_persist = regulatory_slice._persist_facts_and_finalize
    calls = 0

    def fail_on_third_month(*args: object, **kwargs: object) -> SliceRunReport:
        nonlocal calls
        calls += 1
        if calls == 3:
            raise RuntimeError("simulated interruption on third month")
        return original_persist(*args, **kwargs)  # type: ignore[arg-type]

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        monkeypatch.setattr(regulatory_slice, "_persist_facts_and_finalize", fail_on_third_month)
        with pytest.raises(RegulatorySliceError) as raised:
            run_backfill(
                connection, outcome, store, source=source, git_sha=GIT_SHA, periods=FOUR_PERIODS
            )

        assert raised.value.code == "internal_error"
        assert "202605" in str(raised.value)
        assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 140

        failed_third = _rows(
            migrated_database_url,
            """
            select ingestion_run_id, status, error_code
            from audit.ingestion_runs
            where parameters ->> 'kind' = 'backfill_period'
              and parameters ->> 'period' = '202605'
            """,
        )
        assert len(failed_third) == 1
        failed_run_id = failed_third[0][0]
        assert isinstance(failed_run_id, UUID)
        assert failed_third[0][1:] == ("failed", "internal_error")

        monkeypatch.setattr(regulatory_slice, "_persist_facts_and_finalize", original_persist)
        resumed = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )

    assert [item.status for item in resumed.periods] == [
        "skipped",
        "skipped",
        "succeeded",
        "succeeded",
    ]
    assert resumed.facts_inserted == 140
    assert resumed.facts_accepted == 140
    assert _scalar(
        migrated_database_url,
        "select restart_of_ingestion_run_id from audit.ingestion_runs where ingestion_run_id = %s",
        (resumed.periods[2].ingestion_run_id,),
    ) == failed_run_id
    assert _scalar(
        migrated_database_url,
        "select restart_of_ingestion_run_id from audit.ingestion_runs where ingestion_run_id = %s",
        (resumed.periods[3].ingestion_run_id,),
    ) is None

    # Compare the resumed facts against the exact rows expected from an uninterrupted run.
    assert outcome.release is not None
    expected_window = parse_period_window(outcome.release, FOUR_PERIODS)
    expected_snapshot = sorted(
        (
            (
                row.entidad,
                row.idconcepto,
                regulatory_slice.SCOPE_BY_SALDO[row.saldo],
                "duration" if row.idconcepto == "40100013" else "instant",
                regulatory_slice.period_bounds(
                    row.periodo, "duration" if row.idconcepto == "40100013" else "instant"
                )[0],
                regulatory_slice.period_bounds(
                    row.periodo, "duration" if row.idconcepto == "40100013" else "instant"
                )[1],
                row.valor.raw,
                row.valor.value,
                "ACCEPT",
            )
            for item in expected_window.slices
            for row in item.rows
            if row.valor is not None
        ),
        key=lambda item: (item[5], item[0], item[1], item[2]),
    )
    assert _fact_snapshot(migrated_database_url) == expected_snapshot


def test_missing_bank_quarantines_only_that_month_and_restarts_when_fixed(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    broken_csv = _synthetic_historical_csv(FOUR_PERIODS, omit_bank={("202604", "040127")})
    fixed_csv = _synthetic_historical_csv(FOUR_PERIODS)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=broken_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
        )

        assert [item.status for item in first.periods] == [
            "succeeded",
            "quarantined",
            "succeeded",
            "succeeded",
        ]
        quarantined = first.periods[1]
        assert first.quarantined_periods == (quarantined,)
        assert quarantined.missing_count == 14
        assert quarantined.error_code == "source_slice_incomplete"
        assert quarantined.facts_inserted == 0
        assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 210
        assert (
            _scalar(
                migrated_database_url,
                "select count(*) from reported.reported_facts where period_end = date '2026-04-30'",
            )
            == 0
        )

        issues = list_open_issues(connection)
        assert len(issues) == 1
        issue = issues[0]
        assert (issue.severity, issue.code, issue.ingestion_run_id) == (
            "BLOCKER",
            "source_slice_incomplete",
            quarantined.ingestion_run_id,
        )
        assert issue.details["missing_combinations"] == [
            {"entidad": "040127", "idconcepto": concept, "saldo": saldo}
            for concept, saldo in sorted(product(WINDOW_CONCEPTS, SALDOS))
        ]

        second = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=fixed_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )

    assert [item.status for item in second.periods] == [
        "no_change",
        "succeeded",
        "no_change",
        "no_change",
    ]
    assert second.quarantined_periods == ()
    assert second.periods[1].facts_inserted == 70
    assert second.periods[1].facts_accepted == 70
    assert _scalar(
        migrated_database_url,
        "select restart_of_ingestion_run_id from audit.ingestion_runs where ingestion_run_id = %s",
        (second.periods[1].ingestion_run_id,),
    ) == quarantined.ingestion_run_id
    assert _scalar(
        migrated_database_url,
        "select restart_of_ingestion_run_id from audit.ingestion_runs where ingestion_run_id = %s",
        (second.periods[0].ingestion_run_id,),
    ) is None
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280


def test_blank_value_quarantines_only_that_month_and_restarts_when_fixed(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    blank_csv = _synthetic_historical_csv(
        FOUR_PERIODS, blank={("202605", "040058", "40100013", "133")}
    )
    fixed_csv = _synthetic_historical_csv(FOUR_PERIODS)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=blank_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
        )

        assert [item.status for item in first.periods] == [
            "succeeded",
            "succeeded",
            "quarantined",
            "succeeded",
        ]
        quarantined = first.periods[2]
        assert quarantined.missing_count == 1
        assert quarantined.error_code == "source_slice_incomplete"
        issues = list_open_issues(connection)
        assert len(issues) == 1
        assert issues[0].details["missing_combinations"] == [
            {"entidad": "040058", "idconcepto": "40100013", "saldo": "133"}
        ]
        assert (
            _scalar(
                migrated_database_url,
                "select count(*) from reported.reported_facts where period_end = date '2026-05-31'",
            )
            == 0
        )

        second = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=fixed_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )

    assert [item.status for item in second.periods] == [
        "no_change",
        "no_change",
        "succeeded",
        "no_change",
    ]
    assert _scalar(
        migrated_database_url,
        "select restart_of_ingestion_run_id from audit.ingestion_runs where ingestion_run_id = %s",
        (second.periods[2].ingestion_run_id,),
    ) == quarantined.ingestion_run_id
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280


def test_backfill_loads_system_total_and_quarantines_month_missing_total(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    missing_total_csv = _synthetic_historical_csv(FOUR_PERIODS, omit_bank={("202604", "5")})

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=missing_total_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
        )
        issues = list_open_issues(connection)

    assert [item.status for item in report.periods] == [
        "succeeded",
        "quarantined",
        "succeeded",
        "succeeded",
    ]
    assert report.periods[1].missing_count == 14
    assert report.periods[1].error_code == "source_slice_incomplete"
    assert len(issues) == 1
    assert issues[0].details["missing_combinations"] == [
        {"entidad": "5", "idconcepto": concept, "saldo": saldo}
        for concept, saldo in sorted(product(WINDOW_CONCEPTS, SALDOS))
    ]
    total_facts = _scalar(
        migrated_database_url,
        "select count(*) from reported.reported_facts f "
        "join registry.regulatory_registrations r using (regulatory_registration_id) "
        "where r.registration_type = 'cnbv_aggregate_code' and r.registration_code = '5'",
    )
    assert total_facts == 42


def test_revised_value_in_new_zip_adds_only_that_pending_fact(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    first_csv = _synthetic_historical_csv(FOUR_PERIODS)
    revised_csv = _synthetic_historical_csv(
        FOUR_PERIODS,
        overrides={("202605", "040012", "40100185", "130"): "999999999.99"},
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=first_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
        )
        second = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=revised_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )
        open_issues = list_open_issues(connection)

    assert [item.status for item in second.periods] == [
        "no_change",
        "no_change",
        "succeeded",
        "no_change",
    ]
    assert (
        second.facts_inserted,
        second.facts_accepted,
        second.facts_pending,
        second.facts_unchanged,
    ) == (1, 0, 1, 279)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 281
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 280
    assert [(item.severity, item.code) for item in open_issues] == [("REVIEW", "source_revision")]
    assert _rows(
        migrated_database_url,
        """
        select supersession_reason, parsed_value
        from reported.reported_facts
        where ingestion_run_id = %s
        """,
        (second.periods[2].ingestion_run_id,),
    ) == [("SOURCE_REVISION", Decimal("999999999.99"))]


def test_newest_month_without_later_month_stays_pending(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    no_later_csv = _synthetic_historical_csv(FOUR_PERIODS, later_period=None)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        report = run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=no_later_csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
        )
        issues = list_open_issues(connection)

    assert [item.facts_accepted for item in report.periods] == [70, 70, 70, 0]
    assert [item.facts_pending for item in report.periods] == [0, 0, 0, 70]
    assert len(issues) == 70
    assert all(
        item.severity == "REVIEW" and item.code == "package_not_eligible" for item in issues
    )
    assert (
        _scalar(migrated_database_url, "select count(*) from serving.current_publishable_facts")
        == 210
    )


def test_slice_first_and_backfill_second_add_no_duplicate(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    slice_periods = period_window("202604", "202606")
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(slice_periods),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        slice_report = ingest_regulatory_slice(
            connection, outcome, store, source=source, git_sha=GIT_SHA
        )
        assert (slice_report.status, slice_report.facts_inserted) == ("succeeded", 72)

        backfill_report = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=slice_periods,
            resume=True,
        )

    assert [item.status for item in backfill_report.periods] == [
        "succeeded",
        "succeeded",
        "succeeded",
    ]
    assert (
        backfill_report.facts_inserted,
        backfill_report.facts_accepted,
        backfill_report.facts_pending,
        backfill_report.facts_unchanged,
    ) == (138, 138, 0, 72)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 210
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 210
    assert _scalar(migrated_database_url, "select count(*) from audit.quality_issues") == 0


def test_changed_rows_sha256_parser_version_or_artifact_is_not_skipped(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    base_csv = _synthetic_historical_csv(FOUR_PERIODS)
    base_outcome = _build_outcome(
        source,
        historical_csv=base_csv,
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    new_artifact_csv = _synthetic_historical_csv(FOUR_PERIODS, distractor_value="404155539382.0")
    new_artifact_outcome = _build_outcome(
        source,
        historical_csv=new_artifact_csv,
        concept_csv=_synthetic_concept_catalog_csv(),
        observed_at=OBSERVED_AT + timedelta(days=1),
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection, base_outcome, store, source=source, git_sha=GIT_SHA, periods=FOUR_PERIODS
        )

        # 1. Changed rows_sha256 on one month prevents skipping only that month.
        def altered_hash(release: ObservedRelease, periods: Sequence[str]) -> PeriodWindow:
            parsed = parse_period_window(release, periods)
            updated = tuple(
                dataclasses.replace(item, rows_sha256="f" * 64)
                if item.period.raw == "202604"
                else item
                for item in parsed.slices
            )
            return dataclasses.replace(parsed, slices=updated)

        monkeypatch.setattr(backfill, "parse_period_window", altered_hash)
        sha_report = run_backfill(
            connection,
            base_outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )
        assert [item.status for item in sha_report.periods] == [
            "skipped",
            "no_change",
            "skipped",
            "skipped",
        ]
        monkeypatch.setattr(backfill, "parse_period_window", parse_period_window)

        # 2. Changed parser version prevents skipping every month.
        monkeypatch.setattr(backfill, "PARSER_VERSION", "2")
        parser_report = run_backfill(
            connection,
            base_outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )
        assert [item.status for item in parser_report.periods] == ["no_change"] * 4
        monkeypatch.setattr(backfill, "PARSER_VERSION", PARSER_VERSION)

        # 3. Changed historical artifact prevents skipping every month.
        artifact_report = run_backfill(
            connection,
            new_artifact_outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=True,
        )
        assert [item.status for item in artifact_report.periods] == ["no_change"] * 4

    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280


def test_month_local_determinism_error_quarantines_only_that_month(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    store = LocalArtifactStore(tmp_path)

    def mutate_april(release: ObservedRelease, periods: Sequence[str]) -> PeriodWindow:
        parsed = parse_period_window(release, periods)
        updated_slices = []
        for item in parsed.slices:
            if item.period.raw == "202604":
                mutated = (
                    dataclasses.replace(item.rows[0], valor=SourceNumber.parse("1.0")),
                    *item.rows[1:],
                )
                updated_slices.append(dataclasses.replace(item, rows=mutated))
            else:
                updated_slices.append(item)
        return dataclasses.replace(parsed, slices=tuple(updated_slices))

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection, outcome, store, source=source, git_sha=GIT_SHA, periods=FOUR_PERIODS
        )
        monkeypatch.setattr(backfill, "parse_period_window", mutate_april)
        report = run_backfill(
            connection,
            outcome,
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            resume=False,
        )
        issues = list_open_issues(connection)

    assert [item.status for item in report.periods] == [
        "no_change",
        "quarantined",
        "no_change",
        "no_change",
    ]
    assert report.periods[1].error_code == "determinism_violation"
    assert [(item.severity, item.code) for item in issues] == [
        ("BLOCKER", "determinism_violation")
    ]
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280


def test_database_failure_stops_backfill_and_keeps_committed_months(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    store = LocalArtifactStore(tmp_path)

    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute(
            """
            create function reported.fail_on_may_2026()
            returns trigger
            language plpgsql
            as $$
            begin
                if new.period_end = date '2026-05-31' then
                    raise exception 'simulated database failure in 202605';
                end if;
                return new;
            end;
            $$
            """
        )
        admin.execute(
            """
            create trigger test_fail_on_may_2026
            before insert on reported.reported_facts
            for each row execute function reported.fail_on_may_2026()
            """
        )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            run_backfill(
                connection, outcome, store, source=source, git_sha=GIT_SHA, periods=FOUR_PERIODS
            )

    assert raised.value.code == "database_failed"
    assert "202605" in str(raised.value)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 140
    period_runs = _rows(
        migrated_database_url,
        """
        select parameters ->> 'period', status, error_code
        from audit.ingestion_runs
        where parameters ->> 'kind' = 'backfill_period'
        order by created_at
        """,
    )
    assert period_runs == [
        ("202603", "succeeded", None),
        ("202604", "succeeded", None),
        ("202605", "failed", "database_failed"),
    ]


@cache
def _snapshot(csv: bytes, days: int) -> ObservationOutcome:
    """Build each snapshot once: a ZIP built again can differ in its timestamp."""
    return _build_outcome(
        _bundle_and_source()[1],
        historical_csv=csv,
        concept_csv=_synthetic_concept_catalog_csv(),
        observed_at=OBSERVED_AT + timedelta(days=days),
    )


def _run(
    database_url: str, tmp_path: Path, csv: bytes, *, days: int = 0, **options: Any
) -> BackfillReport:
    """Run one backfill of the four months on its own connection."""
    _, source = _bundle_and_source()
    outcome = _snapshot(csv, days)
    with psycopg.connect(database_url) as connection:
        return run_backfill(
            connection,
            outcome,
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=FOUR_PERIODS,
            **options,
        )


def _publish_definitions(
    database_url: str, edit: Callable[[dict[str, Any]], None] | None = None
) -> None:
    with psycopg.connect(database_url) as connection:
        _publish(connection, _bundle_and_source()[0] if edit is None else _edited_bundle(edit))


def _rename_banorte(documents: dict[str, Any]) -> None:
    institution = _item(documents["institutions"]["institutions"], "banorte")
    institution["definition_version"] = 2
    institution["canonical_label"] = "Banorte renamed"


def _statuses(report: BackfillReport) -> list[str]:
    return [item.status for item in report.periods]


def test_same_gap_keeps_one_open_issue_across_reruns(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    broken = _synthetic_historical_csv(FOUR_PERIODS, omit_bank={("202604", "040127")})
    first = _run(migrated_database_url, tmp_path, broken)
    again = _run(migrated_database_url, tmp_path, broken)

    # A failed run is never a checkpoint, even with the same rows and file.
    assert _statuses(again) == ["skipped", "quarantined", "skipped", "skipped"]
    assert again.periods[1].ingestion_run_id != first.periods[1].ingestion_run_id
    assert _scalar(migrated_database_url, "select count(*) from audit.quality_issues") == 1

    wider = _synthetic_historical_csv(
        FOUR_PERIODS, omit_bank={("202604", "040127"), ("202604", "040012")}
    )
    _run(migrated_database_url, tmp_path, wider, days=1)
    assert _scalar(migrated_database_url, "select count(*) from audit.quality_issues") == 2


def test_new_institution_definitions_are_not_skipped(
    migrated_database_url: str, tmp_path: Path
) -> None:
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    _publish_definitions(migrated_database_url)
    _run(migrated_database_url, tmp_path, csv)
    _publish_definitions(migrated_database_url, _rename_banorte)
    assert _statuses(_run(migrated_database_url, tmp_path, csv)) == ["no_change"] * 4


@pytest.mark.parametrize("already_loaded", [False, True], ids=["new", "checkpointed"])
@pytest.mark.parametrize("incomplete", [False, True], ids=["complete", "gap"])
def test_newer_snapshot_cataloged_midway_stops_the_load(
    migrated_database_url: str, tmp_path: Path, already_loaded: bool, incomplete: bool
) -> None:
    _publish_definitions(migrated_database_url)
    omitted = {("202604", "040127")} if incomplete else None
    old = _synthetic_historical_csv(FOUR_PERIODS, omit_bank=omitted)
    new = _synthetic_historical_csv(FOUR_PERIODS, distractor_value="404155539382.0")
    if already_loaded:
        _run(migrated_database_url, tmp_path, old)
    issues = """
        select count(*) from audit.quality_issues where issue_code = 'source_slice_incomplete'
    """
    before = _scalar(migrated_database_url, issues)

    def load_newer(item: BackfillPeriodReport) -> None:
        if item.period == "202603":
            _run(migrated_database_url, tmp_path, new, days=1)

    with pytest.raises(RegulatorySliceError) as raised:
        _run(migrated_database_url, tmp_path, old, on_period=load_newer)

    assert raised.value.code == "release_superseded"
    assert "202604" in str(raised.value)
    assert _scalar(migrated_database_url, issues) == before
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280


def test_definitions_changed_midway_stop_the_load(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)

    def rename(item: BackfillPeriodReport) -> None:
        if item.period == "202603":
            _publish_definitions(migrated_database_url, _rename_banorte)

    with pytest.raises(RegulatorySliceError) as raised:
        _run(
            migrated_database_url,
            tmp_path,
            _synthetic_historical_csv(FOUR_PERIODS),
            on_period=rename,
        )
    assert raised.value.code == "definitions_changed"
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 70


@pytest.mark.parametrize("code", ["concept_unresolved", "scope_unresolved", "label_mismatch"])
def test_errors_about_shared_definitions_stop_the_load(
    migrated_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    _publish_definitions(migrated_database_url)

    def fail(*_: object, **__: object) -> object:
        raise RegulatorySliceError(code, "simulated")

    monkeypatch.setattr(regulatory_slice, "_resolve_concepts", fail)
    with pytest.raises(RegulatorySliceError) as raised:
        _run(migrated_database_url, tmp_path, _synthetic_historical_csv(FOUR_PERIODS))
    assert raised.value.code == code
    assert "202603" in str(raised.value)


def test_interrupt_inside_a_month_rolls_it_back_and_resumes(
    migrated_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    original = regulatory_slice._load_observed_heads
    calls = 0

    def interrupt_second_month(*args: Any, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise KeyboardInterrupt
        return original(*args, **kwargs)

    monkeypatch.setattr(regulatory_slice, "_load_observed_heads", interrupt_second_month)
    with pytest.raises(KeyboardInterrupt):
        _run(migrated_database_url, tmp_path, csv)
    monkeypatch.setattr(regulatory_slice, "_load_observed_heads", original)

    interrupted = _rows(
        migrated_database_url,
        """
        select ingestion_run_id, parameters ->> 'period'
        from audit.ingestion_runs
        where status = 'failed' and error_code = 'interrupted'
        """,
    )
    assert [row[1] for row in interrupted] == ["202604"]
    resumed = _run(migrated_database_url, tmp_path, csv)
    assert _statuses(resumed) == ["skipped", "succeeded", "succeeded", "succeeded"]
    restart = (
        "select restart_of_ingestion_run_id from audit.ingestion_runs where ingestion_run_id = %s"
    )
    assert (
        _scalar(migrated_database_url, restart, (resumed.periods[1].ingestion_run_id,))
        == interrupted[0][0]
    )
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280

    # The failure is already repaired, so a later run of that month is not a restart.
    later = _run(migrated_database_url, tmp_path, csv, resume=False)
    assert (
        _scalar(migrated_database_url, restart, (later.periods[1].ingestion_run_id,)) is None
    )


def test_file_in_the_fixed_layout_loads_with_its_exact_text(
    migrated_database_url: str, tmp_path: Path
) -> None:
    quoted = _synthetic_historical_csv(FOUR_PERIODS).decode("ascii").split("\r\n")
    rows = [line.rsplit(",", 3) for line in quoted[1:-1]]
    fixed = [
        f"{head},{period.strip(chr(34))},{saldo},{Decimal(valor):.5f}"
        for head, period, saldo, valor in rows
    ]
    fixed[1] = fixed[1].replace(",100000.25000", ",-0.00000")
    csv = ("\r\n".join([quoted[0], *fixed]) + "\r\n").encode("ascii")
    _publish_definitions(migrated_database_url)

    assert _statuses(_run(migrated_database_url, tmp_path, csv)) == ["succeeded"] * 4
    assert _rows(
        migrated_database_url,
        """
        select raw_value, parsed_value
        from reported.reported_facts
        where raw_value in ('-0.00000', '100013.25000')
        order by raw_value
        """,
    ) == [("-0.00000", Decimal(0)), ("100013.25000", Decimal("100013.25"))]


def test_concurrent_backfills_create_each_fact_once(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(_run, migrated_database_url, tmp_path, csv) for _ in range(3)]
        reports = [future.result(timeout=60) for future in futures]

    assert sum(report.facts_inserted for report in reports) == 280
    assert all(report.quarantined_count == 0 for report in reports)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 280
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 280


def test_window_after_the_source_ends_is_an_operator_error(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS[:3], later_period=None)
    with pytest.raises(RegulatorySliceError) as raised:
        _run(migrated_database_url, tmp_path, csv)
    assert raised.value.code == "window_beyond_source"
    assert _scalar(migrated_database_url, "select count(*) from audit.quality_issues") == 0


def test_closed_months_only_refuses_the_newest_month_before_any_month_is_written(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    _, source = _bundle_and_source()

    def load(later_period: str | None) -> BackfillReport:
        csv = _synthetic_historical_csv(FOUR_PERIODS, later_period=later_period)
        with psycopg.connect(migrated_database_url) as connection:
            return run_backfill(
                connection,
                _build_outcome(
                    source,
                    historical_csv=csv,
                    concept_csv=_synthetic_concept_catalog_csv(),
                ),
                LocalArtifactStore(tmp_path),
                source=source,
                git_sha=GIT_SHA,
                periods=FOUR_PERIODS,
                closed_months_only=True,
            )

    with pytest.raises(RegulatorySliceError) as raised:
        load(None)
    assert raised.value.code == "window_beyond_source"
    assert "newest month" in str(raised.value)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0
    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from audit.ingestion_runs "
            "where parameters ->> 'kind' = 'backfill_period'",
        )
        == 0
    )


def test_quarantine_that_cannot_be_recorded_stops_the_load(
    migrated_database_url: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _publish_definitions(migrated_database_url)

    def month_problem(*_: object, **__: object) -> object:
        raise RegulatorySliceError("identity_conflict", "simulated")

    def cannot_write(*_: object, **__: object) -> None:
        raise psycopg.OperationalError("simulated")

    monkeypatch.setattr(regulatory_slice, "_load_observed_heads", month_problem)
    monkeypatch.setattr(regulatory_slice, "_finish_failed_run", cannot_write)
    with pytest.raises(RegulatorySliceError) as raised:
        _run(migrated_database_url, tmp_path, _synthetic_historical_csv(FOUR_PERIODS))
    assert raised.value.code == "database_failed"
    assert "202603" in str(raised.value)


# CLI validation and exit codes


@pytest.mark.parametrize(
    "args",
    [
        [
            "backfill",
            "--source",
            "cnbv_bulletin",
            "--from",
            "2026-04",
            "--to",
            "2026-06",
            "--store",
            "local",
        ],
        [
            "backfill",
            "--source",
            "cnbv_portfolio",
            "--from",
            "202604",
            "--to",
            "2026-06",
            "--store",
            "local",
        ],
        [
            "backfill",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2026-13",
            "--to",
            "2026-13",
            "--store",
            "local",
        ],
        [
            "backfill",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2026-06",
            "--to",
            "2026-04",
            "--store",
            "local",
        ],
        [
            "backfill",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2021-12",
            "--to",
            "2022-01",
            "--store",
            "local",
        ],
    ],
)
def test_cli_backfill_validates_before_network_or_database(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    def must_not_run(*_: object, **__: object) -> object:
        raise AssertionError("validation must run before settings, network, or database use")

    monkeypatch.setattr(cli, "get_settings", must_not_run)
    monkeypatch.setattr(cli, "HttpArtifactClient", must_not_run)
    monkeypatch.setattr(cli, "PostgresRepository", must_not_run)

    result = runner.invoke(cli.app, args)
    assert result.exit_code != 0


@pytest.mark.parametrize(
    ("extra_args", "expected_resume", "quarantine_second", "expected_exit"),
    [
        ([], True, False, 0),
        (["--no-resume"], False, False, 0),
        (["--closed-months-only"], True, False, 0),
        ([], True, True, 1),
    ],
)
def test_cli_backfill_output_and_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
    extra_args: list[str],
    expected_resume: bool,
    quarantine_second: bool,
    expected_exit: int,
) -> None:
    class FakeClient:
        def __init__(self, **_: object) -> None: ...

        def __enter__(self) -> FakeClient:
            return self

        def __exit__(self, *_: object) -> None: ...

    class FakeAdapter:
        def __init__(self, *_: object, **__: object) -> None: ...

        def observe(self, _client: object) -> ObservationOutcome:
            return _build_outcome(_bundle_and_source()[1])

    class FakeRepository:
        def __init__(self, _database_url: object) -> None: ...

        def connection(self) -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext()

    captured: dict[str, object] = {}

    def fake_run_backfill(
        _connection: object,
        _outcome: object,
        _store: object,
        *,
        source: object,
        git_sha: str,
        periods: Sequence[str],
        resume: bool,
        closed_months_only: bool,
        on_period: Callable[[BackfillPeriodReport], None],
    ) -> BackfillReport:
        captured["periods"] = tuple(periods)
        captured["resume"] = resume
        captured["closed_months_only"] = closed_months_only
        captured["git_sha"] = git_sha
        captured["source"] = source
        second = (
            BackfillPeriodReport(
                period="202605",
                status="quarantined",
                ingestion_run_id=uuid4(),
                row_count=18,
                rows_sha256="b" * 64,
                facts_inserted=0,
                facts_accepted=0,
                facts_pending=0,
                facts_unchanged=0,
                missing_count=6,
                error_code="source_slice_incomplete",
            )
            if quarantine_second
            else BackfillPeriodReport(
                period="202605",
                status="succeeded",
                ingestion_run_id=uuid4(),
                row_count=24,
                rows_sha256="b" * 64,
                facts_inserted=24,
                facts_accepted=24,
                facts_pending=0,
                facts_unchanged=0,
            )
        )
        report = BackfillReport(
            window_ingestion_run_id=uuid4(),
            release_identity_hash="c" * 64,
            periods=(
                BackfillPeriodReport(
                    period="202604",
                    status="succeeded",
                    ingestion_run_id=uuid4(),
                    row_count=24,
                    rows_sha256="a" * 64,
                    facts_inserted=24,
                    facts_accepted=24,
                    facts_pending=0,
                    facts_unchanged=0,
                ),
                second,
            ),
        )
        for item in report.periods:
            on_period(item)
        return report

    settings = Settings(_env_file=None, database_url="host=127.0.0.1 dbname=unused")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "resolve_git_sha", lambda _config_dir: GIT_SHA)
    monkeypatch.setattr(cli, "HttpArtifactClient", FakeClient)
    monkeypatch.setattr(cli, "CnbvPortfolioAdapter", FakeAdapter)
    monkeypatch.setattr(cli, "PostgresRepository", FakeRepository)
    monkeypatch.setattr(cli, "run_backfill", fake_run_backfill)

    result = runner.invoke(
        cli.app,
        [
            "backfill",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2026-04",
            "--to",
            "2026-05",
            "--store",
            "local",
            *extra_args,
        ],
    )

    assert result.exit_code == expected_exit
    assert captured["periods"] == ("202604", "202605")
    assert captured["resume"] is expected_resume
    assert captured["closed_months_only"] is ("--closed-months-only" in extra_args)
    lines = [line for line in result.output.splitlines() if line.strip()]
    assert len(lines) == 3
    assert lines[0].startswith("period 202604 succeeded:")
    assert lines[1].startswith(
        "period 202605 quarantined:" if quarantine_second else "period 202605 succeeded:"
    )
    assert lines[2].startswith("backfill total:")
    if quarantine_second:
        assert "missing=6" in lines[1]
        assert "error=source_slice_incomplete" in lines[1]
        assert "quarantined=1" in lines[2]
    else:
        assert "quarantined=0" in lines[2]
