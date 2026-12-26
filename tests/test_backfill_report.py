"""Integration and CLI tests for the read-only CNBV backfill quality report."""

from __future__ import annotations

import contextlib
from collections.abc import Sequence
from datetime import timedelta
from decimal import Decimal
from itertools import product
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from conftest import FIRST_REVIEWED_INSTITUTIONS
from test_backfill import (
    FOUR_PERIODS,
    SALDOS,
    _publish_definitions,
    _synthetic_concept_catalog_csv,
    _synthetic_historical_csv,
    _table_counts,
)
from test_phase7_scenarios import _head_decision_id, _insert_sql_successor
from test_regulatory_slice import (
    GIT_SHA,
    OBSERVED_AT,
    _build_outcome,
    _bundle_and_source,
    _rows,
    _scalar,
)
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_period_window import (
    WINDOW_CONCEPTS,
    canonical_rows_sha256,
    canonical_value_text,
    expected_combinations,
    parse_period_window,
    period_window,
)
from mx_bank_monitor.ingestion.cnbv_three_period_slice import REQUIRED_SALDO_CODES
from mx_bank_monitor.persistence import backfill_report
from mx_bank_monitor.persistence.backfill import run_backfill
from mx_bank_monitor.persistence.backfill_report import (
    BackfillQualityReport,
    BackfillReportError,
    BackfillWarning,
    MonthQualityIssue,
    MonthQualityReport,
    MonthRunSummary,
    build_backfill_report,
)
from mx_bank_monitor.persistence.quality_issues import flag_fact, insert_issue, resolve_issue
from mx_bank_monitor.persistence.regulatory_slice import (
    RegulatorySliceError,
    record_human_decision,
)
from mx_bank_monitor.settings import Settings

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

runner = CliRunner()

EXPECTED_PER_MONTH = (
    len(FIRST_REVIEWED_INSTITUTIONS) * len(WINDOW_CONCEPTS) * len(REQUIRED_SALDO_CODES)
)
AUDIT_AND_REPORTED_TABLES = (
    "audit.ingestion_runs",
    "audit.ingestion_run_artifacts",
    "audit.review_decisions",
    "audit.quality_issues",
    "audit.quality_issue_resolutions",
    "reported.reported_facts",
    "evidence.source_releases",
    "evidence.source_artifacts",
)


def _run_window_backfill(
    database_url: str,
    tmp_path: Path,
    csv: bytes,
    periods: Sequence[str],
    *,
    days: int = 0,
    resume: bool = True,
) -> None:
    _, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=csv,
        concept_csv=_synthetic_concept_catalog_csv(),
        observed_at=OBSERVED_AT + timedelta(days=days),
    )
    with psycopg.connect(database_url) as connection:
        run_backfill(
            connection,
            outcome,
            LocalArtifactStore(tmp_path),
            source=source,
            git_sha=GIT_SHA,
            periods=periods,
            resume=resume,
        )


def test_clean_load_is_all_ready_and_matches_derived_expected_count(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)

    with psycopg.connect(migrated_database_url) as connection:
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is True
    assert report.source_code == "cnbv_portfolio"
    assert report.warnings == ()
    assert [item.period for item in report.periods] == list(FOUR_PERIODS)
    assert len(expected_combinations("202604")) == EXPECTED_PER_MONTH
    for item in report.periods:
        assert item.status == "ready"
        assert item.ready is True
        assert item.reasons == ()
        assert item.latest_run is not None
        assert item.latest_run == item.latest_completed_run
        assert item.latest_run.status == "succeeded"
        assert item.latest_run.row_count == EXPECTED_PER_MONTH
        assert item.latest_run.error_code is None
        assert item.expected_count == EXPECTED_PER_MONTH
        assert item.observed_count == EXPECTED_PER_MONTH
        assert item.publishable_count == EXPECTED_PER_MONTH
        assert item.pending_count == 0
        assert item.missing_combinations == ()
        assert item.hash_state == "match"
        assert item.rebuilt_rows_sha256 == item.latest_run.rows_sha256
        assert item.open_issues == ()
        assert item.open_issue_count == 0


def test_canonical_rows_sha256_matches_period_window_hash() -> None:
    _, source = _bundle_and_source()
    outcome = _build_outcome(
        source,
        historical_csv=_synthetic_historical_csv(FOUR_PERIODS[:1]),
        concept_csv=_synthetic_concept_catalog_csv(),
    )
    assert outcome.release is not None
    parsed = parse_period_window(outcome.release, FOUR_PERIODS[:1])
    period_slice = parsed.slices[0]

    rebuilt = canonical_rows_sha256(
        (
            row.sector,
            row.idconcepto,
            row.entidad,
            row.periodo.raw,
            row.saldo,
            None if row.valor is None else row.valor.raw,
        )
        for row in reversed(period_slice.rows)
    )
    assert rebuilt == period_slice.rows_sha256


def test_newest_month_pending_without_later_month_blocks_only_that_month(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS, later_period=None)
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)

    with psycopg.connect(migrated_database_url) as connection:
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is False
    assert [item.status for item in report.periods] == ["ready", "ready", "ready", "blocked"]
    newest = report.periods[-1]
    assert newest.expected_count == EXPECTED_PER_MONTH
    assert newest.observed_count == EXPECTED_PER_MONTH
    assert newest.publishable_count == 0
    assert newest.pending_count == EXPECTED_PER_MONTH
    assert newest.missing_combinations == ()
    assert newest.hash_state == "match"
    assert newest.open_issue_count == EXPECTED_PER_MONTH
    assert all(
        issue.severity == "REVIEW" and issue.code == "package_not_eligible"
        for issue in newest.open_issues
    )
    assert newest.reasons == ("open_issues", "pending_review")


def test_missing_month_never_loaded_reports_all_missing_combinations(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    loaded = FOUR_PERIODS[1:]
    csv = _synthetic_historical_csv(loaded)
    _run_window_backfill(migrated_database_url, tmp_path, csv, loaded)

    with psycopg.connect(migrated_database_url) as connection:
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is False
    assert [item.status for item in report.periods] == ["blocked", "ready", "ready", "ready"]
    missing_month = report.periods[0]
    assert missing_month.period == "202603"
    assert missing_month.latest_run is None
    assert missing_month.latest_completed_run is None
    assert missing_month.observed_count == 0
    assert missing_month.publishable_count == 0
    assert missing_month.pending_count == 0
    assert missing_month.missing_combinations == expected_combinations("202604")
    assert missing_month.hash_state == "not_available"
    assert missing_month.rebuilt_rows_sha256 is None
    assert missing_month.open_issues == ()
    assert missing_month.reasons == ("missing_values", "no_completed_run")


def test_quarantined_month_reports_failed_run_open_blocker_and_missing_combinations(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS, omit_bank={("202604", "040127")})
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)

    with psycopg.connect(migrated_database_url) as connection:
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is False
    assert [item.status for item in report.periods] == ["ready", "blocked", "ready", "ready"]
    quarantined = report.periods[1]
    assert quarantined.latest_run is not None
    assert quarantined.latest_run.status == "failed"
    assert quarantined.latest_run.error_code == "source_slice_incomplete"
    assert quarantined.latest_run.row_count == EXPECTED_PER_MONTH - 10
    assert quarantined.latest_completed_run is None
    assert quarantined.observed_count == 0
    assert quarantined.publishable_count == 0
    assert quarantined.pending_count == 0
    assert quarantined.missing_combinations == expected_combinations("202604")
    assert quarantined.hash_state == "not_available"
    assert len(quarantined.open_issues) == 1
    assert quarantined.open_issues[0].severity == "BLOCKER"
    assert quarantined.open_issues[0].code == "source_slice_incomplete"
    assert quarantined.open_issues[0].ingestion_run_id == quarantined.latest_run.ingestion_run_id
    assert quarantined.reasons == (
        "latest_run_failed",
        "missing_values",
        "no_completed_run",
        "open_issues",
    )


def test_month_that_failed_after_earlier_completed_run_blocks_with_latest_run_failed(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    first_csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, first_csv, FOUR_PERIODS)

    # Trigger an operational database failure when a later run tries to insert a revised 202605.
    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute(
            """
            create function reported.fail_on_may_revision()
            returns trigger
            language plpgsql
            as $$
            begin
                if new.period_end = date '2026-05-31' then
                    raise exception 'simulated failure after earlier success';
                end if;
                return new;
            end;
            $$
            """
        )
        admin.execute(
            """
            create trigger test_fail_on_may_revision
            before insert on reported.reported_facts
            for each row execute function reported.fail_on_may_revision()
            """
        )

    revised_csv = _synthetic_historical_csv(
        FOUR_PERIODS,
        overrides={("202605", "040012", "40100185", "130"): "999999999.99"},
    )
    with pytest.raises(RegulatorySliceError) as raised:
        _run_window_backfill(
            migrated_database_url,
            tmp_path,
            revised_csv,
            FOUR_PERIODS,
            days=1,
            resume=False,
        )
    assert raised.value.code == "database_failed"

    with psycopg.connect(migrated_database_url) as connection:
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is False
    assert [item.status for item in report.periods] == ["ready", "ready", "blocked", "ready"]
    failed_month = report.periods[2]
    assert failed_month.latest_run is not None
    assert failed_month.latest_run.status == "failed"
    assert failed_month.latest_run.error_code == "database_failed"
    assert failed_month.latest_completed_run is not None
    assert failed_month.latest_completed_run.status == "succeeded"
    assert failed_month.latest_completed_run.ingestion_run_id != (
        failed_month.latest_run.ingestion_run_id
    )
    assert failed_month.observed_count == EXPECTED_PER_MONTH
    assert failed_month.publishable_count == EXPECTED_PER_MONTH
    assert failed_month.pending_count == 0
    assert failed_month.hash_state == "match"
    assert failed_month.open_issues == ()
    assert failed_month.reasons == ("latest_run_failed",)


def _report(database_url: str) -> BackfillQualityReport:
    with psycopg.connect(database_url) as connection:
        return build_backfill_report(
            connection, source_code="cnbv_portfolio", periods=FOUR_PERIODS
        )


def test_same_amount_in_another_text_is_a_note_and_not_a_block(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    key = ("202605", "040012", "40100185", "130")
    for days, text in enumerate(("0.01", "1e-02")):
        csv = _synthetic_historical_csv(FOUR_PERIODS, overrides={key: text})
        _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS, days=days)

    report = _report(migrated_database_url)
    assert report.ready is True
    assert [item.hash_state for item in report.periods] == [
        "match",
        "match",
        "text_differs",
        "match",
    ]
    assert [item.notes for item in report.periods] == [(), (), ("text_differs",), ()]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.01", "0.01"),
        ("1e-02", "0.01"),
        ("-0.00000", "0"),
        ("1200.50000", "1200.5"),
        ("1200", "1200"),
        ("1.2E+3", "1200"),
        ("12345678901234567890123456789012.10", "12345678901234567890123456789012.1"),
    ],
)
def test_canonical_value_text_is_exact(raw: str, expected: str) -> None:
    assert canonical_value_text(Decimal(raw)) == expected


def _insert_later_run(database_url: str, parameters: str, status: str) -> None:
    """Copy the newest run of the same kind as a later one that ended in another way."""
    error = ("source_row_invalid", "Synthetic failure.") if status == "failed" else (None, None)
    with psycopg.connect(database_url) as connection:
        row = connection.execute(
            """
            insert into audit.ingestion_runs (
                source_id, source_definition_version, trigger_kind, status,
                parser_implementation_key, parser_implementation_version,
                identity_definition_hash, git_sha, parameters
            )
            select source_id, source_definition_version, trigger_kind, 'pending',
                parser_implementation_key, parser_implementation_version,
                identity_definition_hash, git_sha, parameters
            from audit.ingestion_runs
            where parameters @> %s::jsonb
            order by created_at desc
            limit 1
            returning ingestion_run_id
            """,
            (parameters,),
        ).fetchone()
        assert row is not None
        connection.execute(
            "update audit.ingestion_runs set status = 'running' where ingestion_run_id = %s",
            (row[0],),
        )
        if status != "running":
            connection.execute(
                """
                update audit.ingestion_runs
                set status = %s, error_code = %s, error_summary = %s
                where ingestion_run_id = %s
                """,
                (status, *error, row[0]),
            )


def test_later_failed_load_blocks_every_month_it_covered(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)
    _insert_later_run(migrated_database_url, '{"kind": "backfill_window"}', "failed")

    report = _report(migrated_database_url)
    assert {item.reasons for item in report.periods} == {("latest_load_failed",)}

    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS, days=1)
    assert _report(migrated_database_url).ready is True


def test_unfinished_run_is_noted_and_does_not_hide_a_failure(
    migrated_database_url: str, tmp_path: Path
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)
    may = '{"kind": "backfill_period", "period": "202605"}'
    _insert_later_run(migrated_database_url, may, "running")

    report = _report(migrated_database_url)
    assert report.ready is True
    assert [item.notes for item in report.periods] == [(), (), ("unfinished_run",), ()]

    _insert_later_run(migrated_database_url, may, "failed")
    _insert_later_run(migrated_database_url, may, "running")
    month = _report(migrated_database_url).periods[2]
    assert month.notes == ("unfinished_run",)
    assert month.reasons == ("latest_run_failed",)

    # An ordinary load must not skip the failed month because of its older checkpoint.
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS, days=1)
    repaired = _report(migrated_database_url)
    assert repaired.ready is True
    assert [item.notes for item in repaired.periods] == [()] * 4


def test_hash_mismatch_detected_after_accepted_manual_revision(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)

    april_fact = _scalar(
        migrated_database_url,
        """
        select f.reported_fact_id
        from serving.current_observed_facts as f
        join registry.regulatory_registrations as reg using (regulatory_registration_id)
        join registry.regulatory_concepts as rc using (regulatory_concept_id)
        join registry.reporting_scopes as rs using (reporting_scope_id)
        where f.period_end = date '2026-04-30'
          and reg.registration_code = '040012'
          and rc.external_code = '40100185'
          and rs.scope_code = 'individual_legal_entity'
        """,
    )
    assert type(april_fact) is int

    with psycopg.connect(migrated_database_url) as connection:
        successor_id = _insert_sql_successor(
            connection,
            predecessor_id=april_fact,
            supersession_reason="EXTRACTION_CORRECTION",
            parser_version="2",
            raw_value="888888888.88",
            parsed_value=Decimal("888888888.88"),
        )
        record_human_decision(
            connection,
            reported_fact_id=successor_id,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Accepted manual extraction correction.",
            expected_head_decision_id=None,
        )
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is False
    assert [item.status for item in report.periods] == ["ready", "blocked", "ready", "ready"]
    april = report.periods[1]
    assert april.latest_completed_run is not None
    assert april.observed_count == EXPECTED_PER_MONTH
    assert april.publishable_count == EXPECTED_PER_MONTH
    assert april.pending_count == 0
    assert april.open_issues == ()
    assert april.hash_state == "mismatch"
    assert april.rebuilt_rows_sha256 is not None
    assert april.rebuilt_rows_sha256 != april.latest_completed_run.rows_sha256
    assert april.reasons == ("hash_mismatch",)


def test_open_review_flag_blocks_and_resolved_issues_do_not_block(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    broken_csv = _synthetic_historical_csv(FOUR_PERIODS, omit_bank={("202604", "040127")})
    fixed_csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, broken_csv, FOUR_PERIODS, days=0)
    _run_window_backfill(migrated_database_url, tmp_path, fixed_csv, FOUR_PERIODS, days=1)

    may_fact = _scalar(
        migrated_database_url,
        """
        select reported_fact_id
        from serving.current_observed_facts
        where period_end = date '2026-05-31'
        order by reported_fact_id
        limit 1
        """,
    )
    assert type(may_fact) is int

    with psycopg.connect(migrated_database_url) as connection:
        # 1. April still has the open BLOCKER issue from its earlier quarantined run.
        before = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )
        assert before.periods[1].status == "blocked"
        assert before.periods[1].reasons == ("open_issues",)
        assert len(before.periods[1].open_issues) == 1
        quarantine_issue_id = before.periods[1].open_issues[0].quality_issue_id

        # 2. Flagging a May fact with REVIEW revokes it and blocks May.
        flag_fact(
            connection,
            reported_fact_id=may_fact,
            severity="REVIEW",
            code="manual_check",
            actor_key="analyst_one",
            reason="Checking May balance.",
        )
        # An informational WARNING on another fact must never block.
        march_fact = _scalar(
            migrated_database_url,
            "select reported_fact_id from serving.current_observed_facts "
            "where period_end = date '2026-03-31' limit 1",
        )
        assert type(march_fact) is int
        with connection.transaction():
            connection.execute("set local role service_role")
            insert_issue(
                connection,
                code="informational_note",
                severity="WARNING",
                details={"note": "must not block"},
                reported_fact_id=march_fact,
            )

        flagged = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )
        assert flagged.periods[0].status == "ready"
        assert flagged.periods[2].status == "blocked"
        assert flagged.periods[2].publishable_count == EXPECTED_PER_MONTH - 1
        assert flagged.periods[2].pending_count == 1
        assert flagged.periods[2].open_issue_count == 1
        assert flagged.periods[2].open_issues[0].severity == "REVIEW"
        assert flagged.periods[2].open_issues[0].code == "manual_check"
        assert flagged.periods[2].reasons == ("open_issues", "pending_review")

        # 3. Resolve April's BLOCKER and re-accept May's fact (settling its REVIEW issue).
        resolve_issue(
            connection,
            quality_issue_id=quarantine_issue_id,
            actor_key="analyst_one",
            reason="Reloaded complete April file.",
        )
        revoke_head = _head_decision_id(migrated_database_url, may_fact)
        record_human_decision(
            connection,
            reported_fact_id=may_fact,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Confirmed May balance.",
            expected_head_decision_id=revoke_head,
        )

        resolved = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert resolved.ready is True
    assert [item.status for item in resolved.periods] == ["ready"] * 4
    assert all(item.open_issues == () for item in resolved.periods)


def test_cross_month_warnings_and_exact_boundaries_never_block(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    _publish_definitions(migrated_database_url)
    periods = period_window("202512", "202601")

    overrides: dict[tuple[str, str, str, str], str] = {}
    # Set every duration concept to restart cleanly by default, then override specific boundaries.
    for entidad, saldo in product(FIRST_REVIEWED_INSTITUTIONS, SALDOS):
        overrides[("202512", entidad, "40100013", saldo)] = "1000.0"
        overrides[("202601", entidad, "40100013", saldo)] = "100.0"

    # large_change boundaries on stock concept 40100185 (instant).
    overrides[("202512", "040012", "40100185", "130")] = "1000.0"
    overrides[("202601", "040012", "40100185", "130")] = "1250.0"  # exactly +25% -> counts
    overrides[("202512", "040012", "40100185", "133")] = "1000.0"
    overrides[("202601", "040012", "40100185", "133")] = "1249.99"  # just below +25% -> no
    overrides[("202512", "040072", "40100185", "130")] = "1000.0"
    overrides[("202601", "040072", "40100185", "130")] = "750.0"  # exactly -25% -> counts
    overrides[("202512", "040072", "40100185", "133")] = "1000.0"
    overrides[("202601", "040072", "40100185", "133")] = "750.01"  # just below -25% -> no
    overrides[("202512", "040127", "40100185", "130")] = "0.0"
    overrides[("202601", "040127", "40100185", "130")] = "0.01"  # 0 -> nonzero -> counts
    overrides[("202512", "040127", "40100185", "133")] = "0.0"
    overrides[("202601", "040127", "40100185", "133")] = "0.0"  # 0 -> 0 -> no

    # ytd_not_restarted boundaries on cumulative concept 40100013 (duration).
    overrides[("202512", "040012", "40100013", "130")] = "1000.0"
    overrides[("202601", "040012", "40100013", "130")] = "1000.0"  # equal -> counts
    overrides[("202512", "040012", "40100013", "133")] = "1000.0"
    overrides[("202601", "040012", "40100013", "133")] = "999.99"  # smaller -> no
    overrides[("202512", "040072", "40100013", "130")] = "-1000.0"
    overrides[("202601", "040072", "40100013", "130")] = "-1200.0"  # abs greater -> counts
    overrides[("202512", "040072", "40100013", "133")] = "0.0"
    overrides[("202601", "040072", "40100013", "133")] = "500.0"  # Dec zero -> no
    overrides[("202512", "040127", "40100013", "130")] = "500.0"
    overrides[("202601", "040127", "40100013", "130")] = "0.0"  # Jan zero -> no

    csv = _synthetic_historical_csv(periods, later_period="202602", overrides=overrides)
    _run_window_backfill(migrated_database_url, tmp_path, csv, periods)

    with psycopg.connect(migrated_database_url) as connection:
        report = build_backfill_report(
            connection,
            source_code="cnbv_portfolio",
            periods=periods,
        )

    assert report.ready is True
    assert [item.status for item in report.periods] == ["ready", "ready"]
    assert report.warnings == (
        BackfillWarning(
            code="large_change",
            institution_code="banco_azteca",
            concept_code="40100185",
            scope_code="individual_legal_entity",
            previous_period="202512",
            current_period="202601",
            previous_value=Decimal("0.0"),
            current_value=Decimal("0.01"),
        ),
        BackfillWarning(
            code="large_change",
            institution_code="banorte",
            concept_code="40100185",
            scope_code="individual_legal_entity",
            previous_period="202512",
            current_period="202601",
            previous_value=Decimal("1000.0"),
            current_value=Decimal("750.0"),
        ),
        BackfillWarning(
            code="large_change",
            institution_code="bbva_mexico",
            concept_code="40100185",
            scope_code="individual_legal_entity",
            previous_period="202512",
            current_period="202601",
            previous_value=Decimal("1000.0"),
            current_value=Decimal("1250.0"),
        ),
        BackfillWarning(
            code="ytd_not_restarted",
            institution_code="banorte",
            concept_code="40100013",
            scope_code="individual_legal_entity",
            previous_period="202512",
            current_period="202601",
            previous_value=Decimal("-1000.0"),
            current_value=Decimal("-1200.0"),
        ),
        BackfillWarning(
            code="ytd_not_restarted",
            institution_code="bbva_mexico",
            concept_code="40100013",
            scope_code="individual_legal_entity",
            previous_period="202512",
            current_period="202601",
            previous_value=Decimal("1000.0"),
            current_value=Decimal("1000.0"),
        ),
    )


def test_report_writes_nothing_works_read_only_and_requires_idle_connection(
    migrated_database_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _publish_definitions(migrated_database_url)
    csv = _synthetic_historical_csv(FOUR_PERIODS)
    _run_window_backfill(migrated_database_url, tmp_path, csv, FOUR_PERIODS)
    settings: list[object] = []
    load_source_id = backfill_report._load_source_id

    def spy(connection: psycopg.Connection[tuple[object, ...]], source_code: str) -> UUID:
        settings.append(
            connection.execute(
                "select current_setting('transaction_read_only'), "
                "current_setting('transaction_isolation'), current_user"
            ).fetchone()
        )
        return load_source_id(connection, source_code)

    monkeypatch.setattr(backfill_report, "_load_source_id", spy)
    assert _report(migrated_database_url).ready is True
    assert settings == [("on", "repeatable read", "service_role")]
    before = _table_counts(migrated_database_url, AUDIT_AND_REPORTED_TABLES)

    with psycopg.connect(migrated_database_url) as ro_connection:
        ro_connection.execute("set session characteristics as transaction read only")
        ro_connection.commit()
        report = build_backfill_report(
            ro_connection,
            source_code="cnbv_portfolio",
            periods=FOUR_PERIODS,
        )

    assert report.ready is True
    assert _table_counts(migrated_database_url, AUDIT_AND_REPORTED_TABLES) == before

    # Open transaction must be refused before any query runs.
    with psycopg.connect(migrated_database_url) as busy_connection:
        busy_connection.execute("select 1")
        with pytest.raises(BackfillReportError) as raised:
            build_backfill_report(
                busy_connection,
                source_code="cnbv_portfolio",
                periods=FOUR_PERIODS,
            )
        busy_connection.rollback()
    assert raised.value.code == "database_failed"
    assert _rows(migrated_database_url, "select count(*) from reported.reported_facts") == [
        (before["reported.reported_facts"],)
    ]


# CLI validation, output, and exit codes


@pytest.mark.parametrize(
    "args",
    [
        ["backfill-report", "--source", "cnbv_bulletin", "--from", "2026-04", "--to", "2026-06"],
        ["backfill-report", "--source", "cnbv_portfolio", "--from", "202604", "--to", "2026-06"],
        ["backfill-report", "--source", "cnbv_portfolio", "--from", "2026-13", "--to", "2026-13"],
        ["backfill-report", "--source", "cnbv_portfolio", "--from", "2026-06", "--to", "2026-04"],
        ["backfill-report", "--source", "cnbv_portfolio", "--from", "2021-12", "--to", "2022-01"],
    ],
)
def test_cli_backfill_report_validates_before_settings_or_database(
    monkeypatch: pytest.MonkeyPatch,
    args: list[str],
) -> None:
    def must_not_run(*_: object, **__: object) -> object:
        raise AssertionError("validation must run before settings or database use")

    monkeypatch.setattr(cli, "get_settings", must_not_run)
    monkeypatch.setattr(cli, "PostgresRepository", must_not_run)

    result = runner.invoke(cli.app, args)
    assert result.exit_code != 0


def test_cli_backfill_report_ready_output_and_exit_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRepository:
        def __init__(self, _database_url: object) -> None: ...

        def connection(self) -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext()

    captured: dict[str, object] = {}

    def fake_build(
        _connection: object,
        *,
        source_code: str,
        periods: Sequence[str],
    ) -> BackfillQualityReport:
        captured["source_code"] = source_code
        captured["periods"] = tuple(periods)
        run_a = MonthRunSummary(uuid4(), "succeeded", 24, "a1b2c3d4e5f6" + "0" * 52, None)
        run_b = MonthRunSummary(uuid4(), "no_change", 24, "1234567890ab" + "f" * 52, None)
        return BackfillQualityReport(
            source_code=source_code,
            periods=(
                MonthQualityReport(
                    period="202604",
                    status="ready",
                    reasons=(),
                    latest_run=run_a,
                    latest_completed_run=run_a,
                    expected_count=24,
                    observed_count=24,
                    publishable_count=24,
                    pending_count=0,
                    missing_combinations=(),
                    hash_state="match",
                    rebuilt_rows_sha256=run_a.rows_sha256,
                    open_issues=(),
                ),
                MonthQualityReport(
                    period="202605",
                    status="ready",
                    reasons=(),
                    latest_run=run_b,
                    latest_completed_run=run_b,
                    expected_count=24,
                    observed_count=24,
                    publishable_count=24,
                    pending_count=0,
                    missing_combinations=(),
                    hash_state="match",
                    rebuilt_rows_sha256=run_b.rows_sha256,
                    open_issues=(),
                ),
            ),
            warnings=(
                BackfillWarning(
                    code="large_change",
                    institution_code="bbva_mexico",
                    concept_code="40100185",
                    scope_code="individual_legal_entity",
                    previous_period="202604",
                    current_period="202605",
                    previous_value=Decimal("1E-7"),
                    current_value=Decimal("1E+6"),
                ),
            ),
        )

    settings = Settings(_env_file=None, database_url="host=127.0.0.1 dbname=unused")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "PostgresRepository", FakeRepository)
    monkeypatch.setattr(cli, "build_backfill_report", fake_build)

    result = runner.invoke(
        cli.app,
        [
            "backfill-report",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2026-04",
            "--to",
            "2026-05",
        ],
    )

    assert result.exit_code == 0
    assert captured == {"source_code": "cnbv_portfolio", "periods": ("202604", "202605")}
    assert "# Backfill quality report: cnbv_portfolio (2026-04 to 2026-05)" in result.output
    assert "Ready to extend: yes" in result.output
    assert "| 202604 | ready | 24/24 | 24 | 0 | 0 | match | a1b2c3d4e5f6 | - | - |" in result.output
    assert "| 202605 | ready | 24/24 | 24 | 0 | 0 | match | 1234567890ab | - | - |" in result.output
    assert "## Missing values" not in result.output
    assert "## Warnings" in result.output
    assert (
        "| large_change | bbva_mexico | 40100185 | individual_legal_entity "
        "| 202604 | 0.0000001 | 202605 | 1000000 |"
    ) in result.output


def test_cli_backfill_report_blocked_output_missing_section_and_exit_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRepository:
        def __init__(self, _database_url: object) -> None: ...

        def connection(self) -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext()

    failed_run = MonthRunSummary(
        uuid4(),
        "failed",
        18,
        "deadbeef1234" + "0" * 52,
        "source_slice_incomplete",
    )
    fake_report = BackfillQualityReport(
        source_code="cnbv_portfolio",
        periods=(
            MonthQualityReport(
                period="202604",
                status="blocked",
                reasons=(
                    "latest_run_failed",
                    "missing_values",
                    "no_completed_run",
                    "open_issues",
                ),
                latest_run=failed_run,
                latest_completed_run=None,
                expected_count=24,
                observed_count=0,
                publishable_count=0,
                pending_count=0,
                missing_combinations=(("040127", "40100013", "133"),),
                hash_state="not_available",
                rebuilt_rows_sha256=None,
                open_issues=(
                    MonthQualityIssue(
                        quality_issue_id=7,
                        severity="BLOCKER",
                        code="source_slice_incomplete",
                        reported_fact_id=None,
                        ingestion_run_id=failed_run.ingestion_run_id,
                    ),
                ),
            ),
        ),
        warnings=(),
    )

    settings = Settings(_env_file=None, database_url="host=127.0.0.1 dbname=unused")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "PostgresRepository", FakeRepository)
    monkeypatch.setattr(cli, "build_backfill_report", lambda *_, **__: fake_report)

    result = runner.invoke(
        cli.app,
        [
            "backfill-report",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2026-04",
            "--to",
            "2026-04",
        ],
    )

    assert result.exit_code == 1
    assert "Ready to extend: no" in result.output
    assert (
        "| 202604 | blocked | 0/24 | 0 | 0 | 1 | not_available | deadbeef1234 "
        "| latest_run_failed, missing_values, no_completed_run, open_issues |"
    ) in result.output
    assert "## Missing values" in result.output
    assert "| 202604 | 040127 | 40100013 | 133 |" in result.output
    assert "## Warnings" not in result.output


def test_cli_backfill_report_handles_report_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeRepository:
        def __init__(self, _database_url: object) -> None: ...

        def connection(self) -> contextlib.AbstractContextManager[None]:
            return contextlib.nullcontext()

    def fail_build(*_: object, **__: object) -> BackfillQualityReport:
        raise BackfillReportError("database_failed", "Database failure (SQLSTATE 08006).")

    settings = Settings(_env_file=None, database_url="host=127.0.0.1 dbname=unused")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "PostgresRepository", FakeRepository)
    monkeypatch.setattr(cli, "build_backfill_report", fail_build)

    result = runner.invoke(
        cli.app,
        [
            "backfill-report",
            "--source",
            "cnbv_portfolio",
            "--from",
            "2026-04",
            "--to",
            "2026-04",
        ],
    )

    assert result.exit_code == 1
    assert "backfill report failed: Database failure (SQLSTATE 08006)." in result.output
