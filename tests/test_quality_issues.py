"""Tests for quality issues, review workflow rules, and CLI commands (ADR 0014)."""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors, sql
from test_metric_engine import _calculate, _decide, _ingest, _loans_fact
from test_regulatory_slice import (
    FIXTURE_DIR,
    GIT_SHA,
    OBSERVED_AT,
    _build_outcome,
    _bundle_and_source,
    _edited_bundle,
    _item,
    _publish,
    _replace_one_parsed_value,
    _rewrite_csv,
    _rows,
    _scalar,
)
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.config.models import MetricDefinition
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_portfolio import ArtifactFailure, ObservationOutcome
from mx_bank_monitor.ingestion.cnbv_three_period_slice import parse_three_period_slice
from mx_bank_monitor.persistence import quality_issues, regulatory_slice
from mx_bank_monitor.persistence.quality_issues import (
    QualityIssueError,
    flag_fact,
    insert_issue,
    list_open_issues,
    resolve_issue,
)
from mx_bank_monitor.persistence.regulatory_slice import (
    OPERATIONAL_ERROR_CODES,
    RegulatorySliceError,
    ingest_regulatory_slice,
    record_human_decision,
)
from mx_bank_monitor.settings import Settings

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

runner = CliRunner()


@pytest.fixture
def metric() -> MetricDefinition:
    return _bundle_and_source()[0].metrics.metrics[0]


@pytest.fixture
def store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path)


def _ingest_pending_package(url: str, store: LocalArtifactStore) -> list[int]:
    """Ingest a package with no later month so every inserted fact is pending with REVIEW."""
    bundle, source = _bundle_and_source()
    base_csv = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    trimmed_csv = _rewrite_csv(
        base_csv,
        lambda lines: [line for line in lines if ',"202607",' not in line],
    )
    with psycopg.connect(url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection,
            _build_outcome(source, historical_csv=trimmed_csv),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
    fact_ids = _rows(
        url,
        "select reported_fact_id from reported.reported_facts order by reported_fact_id",
    )
    return [int(row[0]) for row in fact_ids if isinstance(row[0], int)]


def _bbva_june_loans_publishable_value(url: str, as_of: object | None = None) -> object:
    if as_of is None:
        return _scalar(
            url,
            """
            select cpf.parsed_value
            from serving.current_publishable_facts as cpf
            join registry.regulatory_registrations as reg
              on reg.regulatory_registration_id = cpf.regulatory_registration_id
            join registry.regulatory_concepts as rc
              on rc.regulatory_concept_id = cpf.regulatory_concept_id
            join registry.reporting_scopes as rs
              on rs.reporting_scope_id = cpf.reporting_scope_id
            where reg.registration_code = '040012'
              and rc.external_code = '40100185'
              and rs.scope_code = 'individual_legal_entity'
              and cpf.period_end = date '2026-06-30'
            """,
        )
    return _scalar(
        url,
        """
        select pf.parsed_value
        from serving.publishable_facts_as_of(%s) as pf
        join registry.regulatory_registrations as reg
          on reg.regulatory_registration_id = pf.regulatory_registration_id
        join registry.regulatory_concepts as rc
          on rc.regulatory_concept_id = pf.regulatory_concept_id
        join registry.reporting_scopes as rs
          on rs.reporting_scope_id = pf.reporting_scope_id
        where reg.registration_code = '040012'
          and rc.external_code = '40100185'
          and rs.scope_code = 'individual_legal_entity'
          and pf.period_end = date '2026-06-30'
        """,
        (as_of,),
    )


@pytest.mark.parametrize("severity", ["REVIEW", "BLOCKER"])
def test_sql_accept_with_open_review_or_blocker_fails_at_commit(
    migrated_database_url: str,
    store: LocalArtifactStore,
    severity: str,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    fact_id = fact_ids[0]
    with psycopg.connect(migrated_database_url) as connection:
        # Remove the package_not_eligible REVIEW issue when testing BLOCKER in isolation.
        if severity == "BLOCKER":
            open_id = _scalar(
                migrated_database_url,
                "select quality_issue_id from audit.open_quality_issues "
                "where reported_fact_id = %s",
                (fact_id,),
            )
            assert isinstance(open_id, int)
            resolve_issue(
                connection,
                quality_issue_id=open_id,
                actor_key="analyst_one",
                reason="Clearing review issue before testing blocker.",
            )
            flag_fact(
                connection,
                reported_fact_id=fact_id,
                severity="BLOCKER",
                code="manual_blocker",
                actor_key="analyst_one",
                reason="Blocking acceptance.",
            )

        with (
            pytest.raises(
                errors.RaiseException,
                match="an accepted fact cannot have an open BLOCKER or REVIEW issue",
            ),
            connection.transaction(),
        ):
            connection.execute("set local role service_role")
            connection.execute(
                """
                insert into audit.review_decisions (
                    reported_fact_id,
                    decision,
                    decided_at,
                    actor_kind,
                    human_actor_key,
                    reason
                )
                values (%s, 'ACCEPT', clock_timestamp(), 'HUMAN', 'analyst_one', 'Unsettled.')
                """,
                (fact_id,),
            )


@pytest.mark.parametrize("severity", ["REVIEW", "BLOCKER"])
def test_sql_issue_on_accepted_fact_without_revoke_fails(
    migrated_database_url: str,
    store: LocalArtifactStore,
    severity: str,
) -> None:
    _ingest(migrated_database_url, store)
    fact_id = _loans_fact(migrated_database_url)
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(
            errors.RaiseException,
            match="an accepted fact cannot have an open BLOCKER or REVIEW issue",
        ),
        connection.transaction(),
    ):
        connection.execute("set local role service_role")
        insert_issue(
            connection,
            code="late_problem",
            severity=severity,
            details={"note": "missing revoke"},
            reported_fact_id=fact_id,
        )


def test_sql_warning_on_accepted_fact_succeeds_without_revoke(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    _ingest(migrated_database_url, store)
    fact_id = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        with connection.transaction():
            connection.execute("set local role service_role")
            issue_id = insert_issue(
                connection,
                code="informational_note",
                severity="WARNING",
                details={"note": "visible only"},
                reported_fact_id=fact_id,
            )
        assert [item.id for item in list_open_issues(connection)] == [issue_id]


def test_sql_non_read_committed_is_refused_for_fact_issues(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(errors.RaiseException, match="read committed"),
        connection.transaction(),
    ):
        connection.execute("set transaction isolation level repeatable read")
        connection.execute("set local role service_role")
        insert_issue(
            connection,
            code="repeatable_check",
            severity="REVIEW",
            details={},
            reported_fact_id=fact_ids[0],
        )


@pytest.mark.parametrize("severity", ["REVIEW", "BLOCKER"])
def test_sql_policy_cannot_resolve_review_or_blocker(
    migrated_database_url: str,
    store: LocalArtifactStore,
    severity: str,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    fact_id = fact_ids[0]
    with psycopg.connect(migrated_database_url) as connection:
        issue_id = flag_fact(
            connection,
            reported_fact_id=fact_id,
            severity=severity,
            code="needs_human",
            actor_key="analyst_one",
            reason="Requires human judgement.",
        )
        with (
            pytest.raises(
                errors.RaiseException,
                match="a system policy may resolve only WARNING issues",
            ),
            connection.transaction(),
        ):
            connection.execute("set local role service_role")
            connection.execute(
                """
                insert into audit.quality_issue_resolutions (
                    quality_issue_id,
                    actor_kind,
                    policy_implementation_key,
                    policy_implementation_version,
                    policy_git_sha,
                    reason
                )
                values (%s, 'SYSTEM_POLICY', 'auto_close', '1', %s, 'Not allowed.')
                """,
                (issue_id, GIT_SHA),
            )


def test_sql_decision_of_another_fact_or_wrong_kind_cannot_settle(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    fact_a, fact_b = fact_ids[0], fact_ids[1]

    with psycopg.connect(migrated_database_url) as connection:
        issue_a = _scalar(
            migrated_database_url,
            "select quality_issue_id from audit.open_quality_issues where reported_fact_id = %s",
            (fact_a,),
        )
        assert isinstance(issue_a, int)

        decision_b = record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Accepting fact B.",
            expected_head_decision_id=None,
        )

        # Decision from fact B cannot settle fact A's REVIEW issue.
        with (
            pytest.raises(
                errors.RaiseException,
                match="only a later human ACCEPT or REJECT",
            ),
            connection.transaction(),
        ):
            connection.execute("set local role service_role")
            connection.execute(
                """
                insert into audit.quality_issue_resolutions (
                    quality_issue_id,
                    actor_kind,
                    human_actor_key,
                    reason,
                    review_decision_id
                )
                values (%s, 'HUMAN', 'analyst_one', 'Cross-fact attempt.', %s)
                """,
                (issue_a, decision_b),
            )

        # REVOKE on the same fact cannot settle a REVIEW issue.
        revoke_b = record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="REVOKE",
            actor_key="analyst_one",
            reason="Revoking fact B.",
            expected_head_decision_id=decision_b,
        )
        review_b = flag_fact(
            connection,
            reported_fact_id=fact_b,
            severity="REVIEW",
            code="second_review",
            actor_key="analyst_one",
            reason="Review after revoke.",
        )
        with (
            pytest.raises(
                errors.RaiseException,
                match="only a later human ACCEPT or REJECT",
            ),
            connection.transaction(),
        ):
            connection.execute("set local role service_role")
            connection.execute(
                """
                insert into audit.quality_issue_resolutions (
                    quality_issue_id,
                    actor_kind,
                    human_actor_key,
                    reason,
                    review_decision_id
                )
                values (%s, 'HUMAN', 'analyst_one', 'Revoke cannot settle.', %s)
                """,
                (review_b, revoke_b),
            )

        # A human ACCEPT cannot settle a BLOCKER issue.
        blocker_b = flag_fact(
            connection,
            reported_fact_id=fact_b,
            severity="BLOCKER",
            code="hard_blocker",
            actor_key="analyst_one",
            reason="Cannot be settled by decision.",
        )
        with (
            pytest.raises(
                errors.RaiseException,
                match="only a later human ACCEPT or REJECT",
            ),
            connection.transaction(),
        ):
            connection.execute("set local role service_role")
            connection.execute(
                """
                insert into audit.quality_issue_resolutions (
                    quality_issue_id,
                    actor_kind,
                    human_actor_key,
                    reason,
                    review_decision_id
                )
                values (%s, 'HUMAN', 'analyst_one', 'Blocker cannot be settled.', %s)
                """,
                (blocker_b, decision_b),
            )


def test_sql_quality_tables_are_append_only(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    issue_id = _scalar(
        migrated_database_url,
        "select quality_issue_id from audit.open_quality_issues where reported_fact_id = %s",
        (fact_ids[0],),
    )
    assert isinstance(issue_id, int)
    with psycopg.connect(migrated_database_url) as connection:
        resolve_issue(
            connection,
            quality_issue_id=issue_id,
            actor_key="analyst_one",
            reason="Resolved for append-only test.",
        )

        # Triggers refuse UPDATE and DELETE even as table owner.
        for statement in (
            "update audit.quality_issues set issue_code = 'edited' where quality_issue_id = %s",
            "delete from audit.quality_issues where quality_issue_id = %s",
            "update audit.quality_issue_resolutions set reason = 'x' where quality_issue_id = %s",
            "delete from audit.quality_issue_resolutions where quality_issue_id = %s",
        ):
            with (
                pytest.raises(errors.RaiseException, match="is append-only"),
                connection.transaction(),
            ):
                connection.execute(statement, (issue_id,))

        # service_role lacks UPDATE and DELETE privileges altogether.
        for statement in (
            "update audit.quality_issues set issue_code = 'edited' where quality_issue_id = %s",
            "delete from audit.quality_issue_resolutions where quality_issue_id = %s",
        ):
            with (
                pytest.raises(errors.InsufficientPrivilege),
                connection.transaction(),
            ):
                connection.execute("set local role service_role")
                connection.execute(statement, (issue_id,))


@pytest.mark.parametrize("role", ["anon", "authenticated"])
def test_sql_anon_and_authenticated_have_no_access(
    migrated_database_url: str,
    role: str,
) -> None:
    for relation in (
        "audit.quality_issues",
        "audit.quality_issue_resolutions",
        "audit.open_quality_issues",
    ):
        for privilege in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            assert not _scalar(
                migrated_database_url,
                "select has_table_privilege(%s, %s, %s)",
                (role, relation, privilege),
            )

    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(errors.InsufficientPrivilege),
        connection.transaction(),
    ):
        connection.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
        connection.execute("select 1 from audit.open_quality_issues")


def test_sql_issue_without_any_link_is_refused(migrated_database_url: str) -> None:
    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(errors.CheckViolation),
        connection.transaction(),
    ):
        connection.execute("set local role service_role")
        insert_issue(
            connection,
            code="unlinked_issue",
            severity="WARNING",
            details={},
        )


def _settle(connection: psycopg.Connection[tuple[object, ...]], issue: int, decision: int) -> None:
    with connection.transaction():
        connection.execute("set local role service_role")
        connection.execute(
            "insert into audit.quality_issue_resolutions "
            "(quality_issue_id, actor_kind, human_actor_key, reason, review_decision_id) "
            "values (%s, 'HUMAN', 'analyst_one', 'Settled.', %s)",
            (issue, decision),
        )


def test_sql_earlier_or_policy_decisions_cannot_settle(
    migrated_database_url: str, store: LocalArtifactStore
) -> None:
    accepted, pending = _ingest_pending_package(migrated_database_url, store)[:2]
    match = "only a later human ACCEPT or REJECT"
    with psycopg.connect(migrated_database_url) as connection:
        earlier = record_human_decision(
            connection,
            reported_fact_id=accepted,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Reviewed.",
            expected_head_decision_id=None,
        )
        issue = flag_fact(
            connection,
            reported_fact_id=accepted,
            severity="REVIEW",
            code="late_problem",
            actor_key="analyst_one",
            reason="Found later.",
        )
        with pytest.raises(errors.RaiseException, match=match):
            _settle(connection, issue, earlier)

        row = connection.execute(
            "insert into audit.review_decisions (reported_fact_id, decision, decided_at, "
            "actor_kind, policy_implementation_key, policy_implementation_version, "
            "policy_git_sha, reason) values (%s, 'REJECT', clock_timestamp(), 'SYSTEM_POLICY', "
            "'auto_reject', '1', %s, 'Automatic.') returning review_decision_id",
            (pending, GIT_SHA),
        ).fetchone()
        connection.commit()
        assert row is not None and isinstance(row[0], int)
        issue_row = connection.execute(
            "select quality_issue_id from audit.open_quality_issues where reported_fact_id = %s",
            (pending,),
        ).fetchone()
        connection.commit()
        assert issue_row is not None and isinstance(issue_row[0], int)
        with pytest.raises(errors.RaiseException, match=match):
            _settle(connection, issue_row[0], row[0])


def test_reject_settles_review_but_leaves_the_blocker_open(
    migrated_database_url: str, store: LocalArtifactStore
) -> None:
    fact_id = _ingest_pending_package(migrated_database_url, store)[0]
    with psycopg.connect(migrated_database_url) as connection:
        blocker = flag_fact(
            connection,
            reported_fact_id=fact_id,
            severity="BLOCKER",
            code="wrong_unit",
            actor_key="analyst_one",
            reason="Unit looks wrong.",
        )
        record_human_decision(
            connection,
            reported_fact_id=fact_id,
            decision="REJECT",
            actor_key="analyst_one",
            reason="Not usable.",
            expected_head_decision_id=None,
        )
        assert [
            item.id for item in list_open_issues(connection) if item.reported_fact_id == fact_id
        ] == [blocker]


def test_open_warning_does_not_prevent_acceptance(
    migrated_database_url: str, store: LocalArtifactStore
) -> None:
    fact_id = _ingest_pending_package(migrated_database_url, store)[0]
    with psycopg.connect(migrated_database_url) as connection:
        with connection.transaction():
            warning = insert_issue(
                connection, code="note", severity="WARNING", details={}, reported_fact_id=fact_id
            )
        record_human_decision(
            connection,
            reported_fact_id=fact_id,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Reviewed.",
            expected_head_decision_id=None,
        )
        assert warning in {item.id for item in list_open_issues(connection)}


def test_sql_issue_waits_for_a_concurrent_decision_on_the_same_fact(
    migrated_database_url: str, store: LocalArtifactStore
) -> None:
    fact_id = _ingest_pending_package(migrated_database_url, store)[0]
    with (
        psycopg.connect(migrated_database_url) as reviewer,
        psycopg.connect(migrated_database_url) as writer,
    ):
        reviewer.execute(
            "insert into audit.review_decisions (reported_fact_id, decision, decided_at, "
            "actor_kind, human_actor_key, reason) "
            "values (%s, 'REJECT', clock_timestamp(), 'HUMAN', 'analyst_one', 'Rejected.')",
            (fact_id,),
        )
        writer.execute("set lock_timeout = '200ms'")
        with pytest.raises(errors.LockNotAvailable):
            insert_issue(
                writer, code="note", severity="REVIEW", details={}, reported_fact_id=fact_id
            )


def test_database_sets_the_times_and_enables_row_security(
    migrated_database_url: str, store: LocalArtifactStore
) -> None:
    fact_id = _ingest_pending_package(migrated_database_url, store)[0]
    with psycopg.connect(migrated_database_url) as connection:
        issue = connection.execute(
            "insert into audit.quality_issues (issue_code, severity, reported_fact_id, "
            "detected_at) values ('note', 'WARNING', %s, '2020-01-01') "
            "returning quality_issue_id, detected_at > now() - interval '1 minute'",
            (fact_id,),
        ).fetchone()
        assert issue is not None and issue[1] is True
        resolution = connection.execute(
            "insert into audit.quality_issue_resolutions (quality_issue_id, actor_kind, "
            "human_actor_key, reason, resolved_at) "
            "values (%s, 'HUMAN', 'analyst_one', 'Seen.', '2020-01-01') "
            "returning resolved_at > now() - interval '1 minute'",
            (issue[0],),
        ).fetchone()
        assert resolution == (True,)
        assert connection.execute(
            "select relrowsecurity from pg_class where oid in "
            "('audit.quality_issues'::regclass, 'audit.quality_issue_resolutions'::regclass)"
        ).fetchall() == [(True,), (True,)]


def test_gap_policy_leaves_unrelated_warnings_open(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    run_id = _calculate(migrated_database_url, metric).calculation_run_id
    fact_id = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        with connection.transaction():
            unrelated = {
                insert_issue(
                    connection,
                    code="missing_input",
                    severity="WARNING",
                    details={"metric_code": "another_metric", "period_end": "2026-06-30"},
                    calculation_run_id=run_id,
                ),
                insert_issue(
                    connection,
                    code="note",
                    severity="WARNING",
                    details={"metric_code": metric.code},
                    reported_fact_id=fact_id,
                ),
            }
        _calculate(migrated_database_url, metric)
        assert {item.id for item in list_open_issues(connection)} == unrelated


def test_flag_fact_successor_revokes_and_restores_predecessor_with_as_of_history(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    bundle, source = _bundle_and_source()
    base_csv = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    old_line = '40,40100185,"040012","202606",130,2196534521928.73'
    new_line = '40,40100185,"040012","202606",130,2196534521999.99'
    revised_csv = _rewrite_csv(
        base_csv,
        lambda lines: [new_line if line == old_line else line for line in lines],
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        first = ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        assert list_open_issues(connection) == []

        second = ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=revised_csv,
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )

        # Successor fact created a REVIEW issue with complete provenance details.
        open_issues = list_open_issues(connection)
        assert len(open_issues) == 1
        revision_issue = open_issues[0]
        assert revision_issue.severity == "REVIEW"
        assert revision_issue.code == "source_revision"
        assert revision_issue.ingestion_run_id == second.ingestion_run_id
        assert revision_issue.reported_fact_id is not None

        successor_id = revision_issue.reported_fact_id
        fact_meta = _rows(
            migrated_database_url,
            """
            select
                f.predecessor_reported_fact_id,
                pred.source_artifact_id,
                f.source_artifact_id
            from reported.reported_facts as f
            join reported.reported_facts as pred
              on pred.reported_fact_id = f.predecessor_reported_fact_id
            where f.reported_fact_id = %s
            """,
            (successor_id,),
        )[0]
        predecessor_id, pred_artifact_id, succ_artifact_id = fact_meta
        assert revision_issue.details == {
            "predecessor_reported_fact_id": predecessor_id,
            "successor_reported_fact_id": successor_id,
            "predecessor_source_artifact_id": str(pred_artifact_id),
            "successor_source_artifact_id": str(succ_artifact_id),
            "predecessor_parser_key": regulatory_slice.PARSER_KEY,
            "predecessor_parser_version": regulatory_slice.PARSER_VERSION,
            "successor_parser_key": regulatory_slice.PARSER_KEY,
            "successor_parser_version": regulatory_slice.PARSER_VERSION,
            "predecessor_source_definition_version": source.definition_version,
            "successor_source_definition_version": source.definition_version,
            "previous_parsed_value": "2196534521928.73",
            "new_parsed_value": "2196534521999.99",
            "new_raw_value": "2196534521999.99",
            "supersession_reason": "SOURCE_REVISION",
        }
        assert (
            _scalar(
                migrated_database_url,
                "select source_artifact_id from audit.quality_issues where quality_issue_id = %s",
                (revision_issue.id,),
            )
            == succ_artifact_id
        )
        assert first.facts_accepted == 72

        # Human ACCEPT settles the REVIEW issue and publishes the successor.
        accept_id = record_human_decision(
            connection,
            reported_fact_id=successor_id,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Verified revised balance.",
            expected_head_decision_id=None,
        )
        assert list_open_issues(connection) == []
        assert _rows(
            migrated_database_url,
            "select actor_kind, human_actor_key, review_decision_id "
            "from audit.quality_issue_resolutions where quality_issue_id = %s",
            (revision_issue.id,),
        ) == [("HUMAN", "analyst_one", accept_id)]
        assert _bbva_june_loans_publishable_value(migrated_database_url) == Decimal(
            "2196534521999.99"
        )
        t_accepted = _scalar(migrated_database_url, "select clock_timestamp()")

        # Flagging the accepted successor appends a HUMAN REVOKE and restores the predecessor.
        blocker_id = flag_fact(
            connection,
            reported_fact_id=successor_id,
            severity="BLOCKER",
            code="suspected_error",
            actor_key="analyst_two",
            reason="Requires second check.",
        )
        revoke_rows = _rows(
            migrated_database_url,
            """
            select review_decision_id, decision, actor_kind, human_actor_key,
                   corrects_review_decision_id, reason
            from audit.review_decisions
            where reported_fact_id = %s
            order by review_decision_id desc
            limit 1
            """,
            (successor_id,),
        )
        assert len(revoke_rows) == 1
        revoke_id = revoke_rows[0][0]
        assert isinstance(revoke_id, int)
        assert revoke_rows[0][1:] == (
            "REVOKE",
            "HUMAN",
            "analyst_two",
            accept_id,
            "Requires second check.",
        )
        assert _bbva_june_loans_publishable_value(migrated_database_url) == Decimal(
            "2196534521928.73"
        )
        t_flagged = _scalar(migrated_database_url, "select clock_timestamp()")

        # Accepting while BLOCKER is open fails with review_conflict.
        with pytest.raises(RegulatorySliceError) as blocked:
            record_human_decision(
                connection,
                reported_fact_id=successor_id,
                decision="ACCEPT",
                actor_key="analyst_one",
                reason="Attempting premature accept.",
                expected_head_decision_id=revoke_id,
            )
        assert blocked.value.code == "review_conflict"

        # Resolving the blocker alone does not publish the successor.
        resolve_issue(
            connection,
            quality_issue_id=blocker_id,
            actor_key="analyst_two",
            reason="False alarm confirmed.",
        )
        assert list_open_issues(connection) == []
        assert _rows(
            migrated_database_url,
            "select actor_kind, human_actor_key, review_decision_id "
            "from audit.quality_issue_resolutions where quality_issue_id = %s",
            (blocker_id,),
        ) == [("HUMAN", "analyst_two", None)]
        assert _bbva_june_loans_publishable_value(migrated_database_url) == Decimal(
            "2196534521928.73"
        )

        # A new human ACCEPT publishes the successor again.
        record_human_decision(
            connection,
            reported_fact_id=successor_id,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Re-accepting after blocker cleared.",
            expected_head_decision_id=revoke_id,
        )
        assert _bbva_june_loans_publishable_value(migrated_database_url) == Decimal(
            "2196534521999.99"
        )
        t_reaccepted = _scalar(migrated_database_url, "select clock_timestamp()")

    # As-of publication reflects every transition cleanly.
    assert _bbva_june_loans_publishable_value(migrated_database_url, t_accepted) == Decimal(
        "2196534521999.99"
    )
    assert _bbva_june_loans_publishable_value(migrated_database_url, t_flagged) == Decimal(
        "2196534521928.73"
    )
    assert _bbva_june_loans_publishable_value(migrated_database_url, t_reaccepted) == Decimal(
        "2196534521999.99"
    )


def test_extraction_correction_issue_and_reject_settlement(
    migrated_database_url: str,
    store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)
        monkeypatch.setattr(regulatory_slice, "PARSER_VERSION", "2")
        monkeypatch.setattr(
            regulatory_slice,
            "parse_three_period_slice",
            _replace_one_parsed_value(
                parse_three_period_slice,
                target_entidad="040012",
                target_concept="40100185",
                target_period="202606",
                target_saldo="130",
                new_raw="2196534521000.0",
            ),
        )
        second = ingest_regulatory_slice(
            connection, outcome, store, source=source, git_sha=GIT_SHA
        )

        open_issues = list_open_issues(connection)
        assert len(open_issues) == 1
        issue = open_issues[0]
        assert issue.severity == "REVIEW"
        assert issue.code == "extraction_correction"
        assert issue.ingestion_run_id == second.ingestion_run_id
        assert issue.reported_fact_id is not None
        assert (
            issue.details["predecessor_source_artifact_id"]
            == issue.details["successor_source_artifact_id"]
        )
        assert issue.details["predecessor_parser_version"] == "1"
        assert issue.details["successor_parser_version"] == "2"
        assert issue.details["supersession_reason"] == "EXTRACTION_CORRECTION"
        assert issue.details["previous_parsed_value"] == "2196534521928.73"
        assert issue.details["new_parsed_value"] == "2196534521000.0"
        assert issue.details["new_raw_value"] == "2196534521000.0"

        reject_id = record_human_decision(
            connection,
            reported_fact_id=issue.reported_fact_id,
            decision="REJECT",
            actor_key="analyst_one",
            reason="Rejecting incorrect parser output.",
            expected_head_decision_id=None,
        )
        assert list_open_issues(connection) == []
        assert _rows(
            migrated_database_url,
            "select review_decision_id from audit.quality_issue_resolutions "
            "where quality_issue_id = %s",
            (issue.id,),
        ) == [(reject_id,)]


def test_ineligible_package_creates_review_issues_for_all_root_facts(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    with psycopg.connect(migrated_database_url) as connection:
        open_issues = list_open_issues(connection)
        assert len(open_issues) == 72
        assert all(
            item.severity == "REVIEW" and item.code == "package_not_eligible"
            for item in open_issues
        )
        assert {item.reported_fact_id for item in open_issues} == set(fact_ids)
        assert all(item.ingestion_run_id is not None for item in open_issues)

        record_human_decision(
            connection,
            reported_fact_id=fact_ids[0],
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Reviewed single root fact.",
            expected_head_decision_id=None,
        )
        assert len(list_open_issues(connection)) == 71


def test_failed_run_creates_one_blocker_and_operational_failure_creates_none(
    migrated_database_url: str,
    store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert frozenset(
        {
            "database_failed",
            "internal_error",
            "interrupted",
            "definitions_changed",
            "artifact_retrieval_failed",
            "artifact_transport_failed",
            "artifact_http_status",
            "window_beyond_source",
        }
    ) == OPERATIONAL_ERROR_CODES

    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)

        # Operational observation failure -> 0 issues.
        op_failure = ObservationOutcome(
            release=None,
            failure=ArtifactFailure(
                artifact_role="historical_series_data",
                observed_url="https://portafolioinfdoctos.cnbv.gob.mx/x.zip",
                error_code="artifact_http_status",
                error_summary="Upstream returned HTTP 503.",
                observed_at=OBSERVED_AT,
                http_status_code=503,
            ),
        )
        with pytest.raises(RegulatorySliceError):
            ingest_regulatory_slice(connection, op_failure, store, source=source, git_sha=GIT_SHA)
        assert list_open_issues(connection) == []

        # Operational finish-failed-run failure (definitions_changed) -> 0 issues.
        def publish_during_parse(release: Any) -> Any:
            def edit(documents: dict[str, Any]) -> None:
                inst = _item(documents["institutions"]["institutions"], "banorte")
                inst["definition_version"] = 2
                inst["canonical_label"] = "Banorte v2"

            with psycopg.connect(migrated_database_url) as other:
                _publish(other, _edited_bundle(edit))
            return parse_three_period_slice(release)

        monkeypatch.setattr(regulatory_slice, "parse_three_period_slice", publish_during_parse)
        with pytest.raises(RegulatorySliceError) as def_changed:
            ingest_regulatory_slice(
                connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
            )
        assert def_changed.value.code == "definitions_changed"
        assert list_open_issues(connection) == []
        monkeypatch.setattr(regulatory_slice, "parse_three_period_slice", parse_three_period_slice)

        # Non-operational observation failure -> 1 BLOCKER issue linked to the run.
        bad_obs = ObservationOutcome(
            release=None,
            failure=ArtifactFailure(
                artifact_role="historical_series_data",
                observed_url="https://portafolioinfdoctos.cnbv.gob.mx/missing.zip",
                error_code="artifact_not_found",
                error_summary="The artifact URL returned HTTP 404.",
                observed_at=OBSERVED_AT,
                http_status_code=404,
            ),
        )
        with pytest.raises(RegulatorySliceError):
            ingest_regulatory_slice(connection, bad_obs, store, source=source, git_sha=GIT_SHA)

        issues_after_obs = list_open_issues(connection)
        assert len(issues_after_obs) == 1
        assert issues_after_obs[0].severity == "BLOCKER"
        assert issues_after_obs[0].code == "artifact_not_found"
        assert issues_after_obs[0].ingestion_run_id is not None

        # Non-operational finish-failed-run failure -> 1 more BLOCKER issue linked to its run.
        concept_bytes = (FIXTURE_DIR / "cat_conceptos_40.fixture.csv").read_bytes()
        altered = concept_bytes.replace(b'"Resultado neto"', b'"Resultado neto alterado"')
        with pytest.raises(RegulatorySliceError) as mismatch:
            ingest_regulatory_slice(
                connection,
                _build_outcome(source, concept_csv=altered),
                store,
                source=source,
                git_sha=GIT_SHA,
            )
        assert mismatch.value.code == "label_mismatch"

        issues_after_mismatch = list_open_issues(connection)
        assert [(item.severity, item.code) for item in issues_after_mismatch] == [
            ("BLOCKER", "artifact_not_found"),
            ("BLOCKER", "label_mismatch"),
        ]
        assert issues_after_mismatch[1].ingestion_run_id is not None
        assert (
            issues_after_mismatch[1].ingestion_run_id != issues_after_mismatch[0].ingestion_run_id
        )


def test_metric_gap_reported_once_then_resolved_and_reopened_if_it_returns(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    _ingest(migrated_database_url, store)
    fact_id = _loans_fact(migrated_database_url)
    _decide(migrated_database_url, fact_id, "REVOKE")

    first = _calculate(migrated_database_url, metric)
    assert len(first.skipped) == 1
    with psycopg.connect(migrated_database_url) as connection:
        open_after_first = list_open_issues(connection)
    assert len(open_after_first) == 1
    first_issue = open_after_first[0]
    assert first_issue.severity == "WARNING"
    assert first_issue.code == "missing_input"
    assert first_issue.calculation_run_id == first.calculation_run_id
    assert first_issue.details == {
        "metric_code": "loans_to_deposits",
        "institution_code": "bbva_mexico",
        "period_end": "2026-06-30",
    }

    # A repeat run does not duplicate the open gap issue.
    second = _calculate(migrated_database_url, metric)
    assert len(second.skipped) == 1
    with psycopg.connect(migrated_database_url) as connection:
        open_after_second = list_open_issues(connection)
    assert [item.id for item in open_after_second] == [first_issue.id]

    # Restoring the fact resolves the WARNING via SYSTEM_POLICY metric_gap_closed v1.
    _decide(migrated_database_url, fact_id, "ACCEPT")
    third = _calculate(migrated_database_url, metric)
    assert third.skipped == ()
    with psycopg.connect(migrated_database_url) as connection:
        assert list_open_issues(connection) == []
    assert _rows(
        migrated_database_url,
        """
        select actor_kind, policy_implementation_key, policy_implementation_version,
               policy_git_sha, review_decision_id
        from audit.quality_issue_resolutions
        where quality_issue_id = %s
        """,
        (first_issue.id,),
    ) == [("SYSTEM_POLICY", "metric_gap_closed", "1", GIT_SHA, None)]

    # If the gap returns later, a new issue row is created.
    _decide(migrated_database_url, fact_id, "REVOKE")
    fourth = _calculate(migrated_database_url, metric)
    with psycopg.connect(migrated_database_url) as connection:
        reopened = list_open_issues(connection)
    assert len(reopened) == 1
    assert reopened[0].id > first_issue.id
    assert reopened[0].calculation_run_id == fourth.calculation_run_id


def test_month_that_loses_every_input_stays_reported(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    _ingest(migrated_database_url, store)
    assert _calculate(migrated_database_url, metric).skipped == ()
    june = date(2026, 6, 30)
    facts = _rows(
        migrated_database_url,
        "select reported_fact_id from serving.current_publishable_facts where period_end = %s",
        (june,),
    )
    for (fact_id,) in facts:
        assert isinstance(fact_id, int)
        _decide(migrated_database_url, fact_id, "REVOKE")

    # The second run must neither lose the gaps nor resolve them.
    for _ in range(2):
        report = _calculate(migrated_database_url, metric)
        assert {(item.period_end, item.reason) for item in report.skipped} == {
            (june, "missing_input")
        }
        assert len(report.skipped) == 4
        with psycopg.connect(migrated_database_url) as connection:
            assert len(list_open_issues(connection)) == 4
    assert _scalar(
        migrated_database_url, "select count(*) from audit.quality_issue_resolutions"
    ) == 0


def test_open_gap_survives_when_its_remaining_inputs_disappear(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    _ingest(migrated_database_url, store)
    for concept in ("gross_loans", None):
        # June never gets a value: it first loses the loans and then everything else.
        for (fact_id,) in _rows(
            migrated_database_url,
            "select reported_fact_id from semantic.canonical_observations_v1 "
            "where period_end = '2026-06-30' and concept_code = coalesce(%s, concept_code)",
            (concept,),
        ):
            assert isinstance(fact_id, int)
            _decide(migrated_database_url, fact_id, "REVOKE")
        assert len(_calculate(migrated_database_url, metric).skipped) == 4
    assert _scalar(
        migrated_database_url, "select count(*) from audit.quality_issue_resolutions"
    ) == 0


def test_institution_without_any_input_is_reported_when_registration_covers_period(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    def add_unreported_bank(documents: dict[str, Any]) -> None:
        institutions = documents["institutions"]["institutions"]
        template = deepcopy(institutions[0])
        template["code"] = "hsbc_mexico"
        template["canonical_label"] = "HSBC Mexico"
        reg = deepcopy(template["registrations"][0])
        reg["registration_code"] = "040021"
        reg["valid_from"] = date(2026, 5, 1)
        reg["valid_to"] = date(2026, 5, 31)
        template["registrations"] = (reg,)
        alias = deepcopy(template["aliases"][0])
        alias["value"] = "HSBC Mexico"
        template["aliases"] = (alias,)
        template["cohorts"] = ()
        documents["institutions"]["institutions"] = (*institutions, template)

    _, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _edited_bundle(add_unreported_bank))
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )

    report = _calculate(migrated_database_url, metric)
    assert report.created == 12
    assert [(item.institution_code, item.period_end, item.reason) for item in report.skipped] == [
        ("hsbc_mexico", date(2026, 5, 31), "missing_input")
    ]
    with psycopg.connect(migrated_database_url) as connection:
        issues = list_open_issues(connection)
    assert len(issues) == 1
    assert issues[0].severity == "WARNING"
    assert issues[0].code == "missing_input"
    assert issues[0].details == {
        "metric_code": "loans_to_deposits",
        "institution_code": "hsbc_mexico",
        "period_end": "2026-05-31",
    }


def test_list_open_issues_orders_by_severity_then_id_and_resolve_errors(
    migrated_database_url: str,
    store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fact_ids = _ingest_pending_package(migrated_database_url, store)
    fact_id = fact_ids[0]

    with psycopg.connect(migrated_database_url) as connection:
        # Resolve the 72 package_not_eligible issues first for a clean ordering check.
        for item in list_open_issues(connection):
            resolve_issue(
                connection,
                quality_issue_id=item.id,
                actor_key="analyst_one",
                reason="Clearing baseline.",
            )

        with connection.transaction():
            connection.execute("set local role service_role")
            warn_id = insert_issue(
                connection,
                code="warn_one",
                severity="WARNING",
                details={"order": 1},
                reported_fact_id=fact_id,
            )
            review_id = insert_issue(
                connection,
                code="review_one",
                severity="REVIEW",
                details={"order": 2},
                reported_fact_id=fact_id,
            )
            blocker_1 = insert_issue(
                connection,
                code="blocker_one",
                severity="BLOCKER",
                details={"order": 3},
                reported_fact_id=fact_id,
            )
            blocker_2 = insert_issue(
                connection,
                code="blocker_two",
                severity="BLOCKER",
                details={"order": 4},
                reported_fact_id=fact_id,
            )

        ordered = list_open_issues(connection)
        assert [item.id for item in ordered] == [blocker_1, blocker_2, review_id, warn_id]
        assert [item.severity for item in ordered] == ["BLOCKER", "BLOCKER", "REVIEW", "WARNING"]

        # Unknown issue raises QualityIssueError.
        with pytest.raises(QualityIssueError) as unknown:
            resolve_issue(
                connection,
                quality_issue_id=999_999,
                actor_key="analyst_one",
                reason="Missing issue.",
            )
        assert unknown.value.code == "issue_not_found"

        # Resolving twice raises QualityIssueError.
        resolve_issue(
            connection,
            quality_issue_id=warn_id,
            actor_key="analyst_one",
            reason="First resolution.",
        )
        with pytest.raises(QualityIssueError) as already_resolved:
            resolve_issue(
                connection,
                quality_issue_id=warn_id,
                actor_key="analyst_one",
                reason="Second resolution.",
            )
        assert already_resolved.value.code == "issue_already_resolved"

        # A concurrent resolution hitting UniqueViolation raises the same QualityIssueError.
        real_check = quality_issues._ensure_issue_open

        def race_resolution(
            conn: quality_issues.DatabaseConnection, issue_id: int
        ) -> None:
            real_check(conn, issue_id)
            monkeypatch.setattr(quality_issues, "_ensure_issue_open", real_check)
            with psycopg.connect(migrated_database_url) as other:
                resolve_issue(
                    other,
                    quality_issue_id=issue_id,
                    actor_key="analyst_two",
                    reason="Concurrent winner.",
                )

        monkeypatch.setattr(quality_issues, "_ensure_issue_open", race_resolution)
        with pytest.raises(QualityIssueError) as concurrent:
            resolve_issue(
                connection,
                quality_issue_id=review_id,
                actor_key="analyst_one",
                reason="Concurrent loser.",
            )
        assert concurrent.value.code == already_resolved.value.code
        assert str(concurrent.value) == str(already_resolved.value)


def test_validation_checks_shared_between_review_and_quality_issues(
    migrated_database_url: str,
) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        for bad_actor in ("BadKey", "1abc", "a" * 129, ""):
            with pytest.raises(QualityIssueError):
                flag_fact(
                    connection,
                    reported_fact_id=1,
                    severity="BLOCKER",
                    code="bad_actor",
                    actor_key=bad_actor,
                    reason="Valid reason.",
                )
            with pytest.raises(QualityIssueError):
                resolve_issue(
                    connection,
                    quality_issue_id=1,
                    actor_key=bad_actor,
                    reason="Valid reason.",
                )
            with pytest.raises(RegulatorySliceError) as review_err:
                record_human_decision(
                    connection,
                    reported_fact_id=1,
                    decision="ACCEPT",
                    actor_key=bad_actor,
                    reason="Valid reason.",
                    expected_head_decision_id=None,
                )
            assert review_err.value.code == "review_conflict"

        for bad_reason in ("   ", "x" * 513, "line1\nline2"):
            with pytest.raises(QualityIssueError):
                flag_fact(
                    connection,
                    reported_fact_id=1,
                    severity="REVIEW",
                    code="bad_reason",
                    actor_key="analyst_one",
                    reason=bad_reason,
                )
            with pytest.raises(QualityIssueError):
                resolve_issue(
                    connection,
                    quality_issue_id=1,
                    actor_key="analyst_one",
                    reason=bad_reason,
                )
            with pytest.raises(RegulatorySliceError) as review_err:
                record_human_decision(
                    connection,
                    reported_fact_id=1,
                    decision="ACCEPT",
                    actor_key="analyst_one",
                    reason=bad_reason,
                    expected_head_decision_id=None,
                )
            assert review_err.value.code == "review_conflict"

        with pytest.raises(QualityIssueError):
            flag_fact(
                connection,
                reported_fact_id=1,
                severity="WARNING",
                code="wrong_severity",
                actor_key="analyst_one",
                reason="Warnings cannot flag facts.",
            )
        with pytest.raises(QualityIssueError) as unknown_fact:
            flag_fact(
                connection,
                reported_fact_id=999_999,
                severity="BLOCKER",
                code="missing_fact",
                actor_key="analyst_one",
                reason="Unknown fact.",
            )
        assert unknown_fact.value.code == "fact_not_found"


def test_cli_flag_list_and_resolve_workflow(
    migrated_database_url: str,
    store: LocalArtifactStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ingest(migrated_database_url, store)
    fact_id = _loans_fact(migrated_database_url)
    settings = Settings(_env_file=None, database_url=migrated_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    empty = runner.invoke(cli.app, ["list-issues"])
    assert empty.exit_code == 0
    assert "no open quality issues" in empty.output

    flagged = runner.invoke(
        cli.app,
        [
            "flag-fact",
            str(fact_id),
            "BLOCKER",
            "--code",
            "manual_audit",
            "--actor",
            "analyst_one",
            "--reason",
            "Needs source check.",
        ],
    )
    assert flagged.exit_code == 0
    assert "quality issue recorded:" in flagged.output
    issue_id = int(flagged.output.strip().split(": ")[1])

    listed = runner.invoke(cli.app, ["list-issues"])
    assert listed.exit_code == 0
    assert f"id={issue_id}" in listed.output
    assert "severity=BLOCKER" in listed.output
    assert "code=manual_audit" in listed.output
    assert f"fact={fact_id}" in listed.output

    resolved = runner.invoke(
        cli.app,
        [
            "resolve-issue",
            str(issue_id),
            "--actor",
            "analyst_two",
            "--reason",
            "Source verified.",
        ],
    )
    assert resolved.exit_code == 0
    assert f"quality issue resolved: {issue_id}" in resolved.output

    after = runner.invoke(cli.app, ["list-issues"])
    assert after.exit_code == 0
    assert "no open quality issues" in after.output


@pytest.mark.parametrize(
    "arguments",
    [
        [
            "flag-fact",
            "1",
            "BLOCKER",
            "--code",
            "manual_audit",
            "--actor",
            "analyst_one",
            "--reason",
            "Needs check.",
        ],
        ["list-issues"],
        ["resolve-issue", "1", "--actor", "analyst_one", "--reason", "Cleared."],
    ],
)
def test_cli_quality_commands_reject_missing_database(
    monkeypatch: pytest.MonkeyPatch,
    arguments: list[str],
) -> None:
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    result = runner.invoke(cli.app, arguments)
    assert result.exit_code != 0
    assert "MBM_DATABASE_URL is not configured" in result.output
