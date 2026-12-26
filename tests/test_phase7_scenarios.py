"""Phase 7 end-to-end tests for revisions, idempotency, and point-in-time queries."""

from __future__ import annotations

import time
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from test_metric_engine import _calculate, _ingest, _loans_fact
from test_regulatory_slice import (
    FIXTURE_DIR,
    GIT_SHA,
    OBSERVED_AT,
    _build_outcome,
    _bundle_and_source,
    _edited_bundle,
    _publish,
    _rewrite_csv,
    _rows,
    _scalar,
)

from mx_bank_monitor.config.models import ConfigBundle, MetricDefinition
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.persistence.definitions import PublishReport, publish_definitions
from mx_bank_monitor.persistence.metric_runs import SkippedMetric, calculate_metric
from mx_bank_monitor.persistence.quality_issues import flag_fact, list_open_issues
from mx_bank_monitor.persistence.regulatory_slice import (
    RegulatorySliceError,
    ingest_regulatory_slice,
    record_human_decision,
)

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

BASE_LOANS_LINE = '40,40100185,"040012","202606",130,2196534521928.73'
BASE_LOANS_VALUE = Decimal("2196534521928.73")
REVISED_B_RAW = "2227046642402.02"
REVISED_B_VALUE = Decimal(REVISED_B_RAW)
REVISED_C_RAW = "2196534522111.11"
REVISED_C_VALUE = Decimal(REVISED_C_RAW)
BASE_RATIO_VALUE = Decimal("0.986299289879092689")
REVISED_B_RATIO_VALUE = Decimal("1.000000000000000000")
DISTRACTOR_LINE = '40,40100001,"040002","200012",130,404155539381.0'
ALT_DISTRACTOR_LINE = '40,40100001,"040002","200012",130,404155539382.0'


@pytest.fixture
def metric() -> MetricDefinition:
    return _bundle_and_source()[0].metrics.metrics[0]


@pytest.fixture
def store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path)


def _base_csv() -> bytes:
    return (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()


def _replace_loans_value(new_raw: str) -> bytes:
    base = _base_csv()
    replacement = f'40,40100185,"040012","202606",130,{new_raw}'
    revised = _rewrite_csv(
        base,
        lambda lines: [replacement if line == BASE_LOANS_LINE else line for line in lines],
    )
    assert revised != base
    return revised


def _corrupt_csv(base: bytes, case: str) -> bytes:
    replacements = {
        "unknown_saldo": '40,40100185,"040012","202606",999,2196534521928.73',
        "unknown_concept": '40,40999999,"040012","202606",130,2196534521928.73',
        "unknown_institution": '40,40100185,"049999","202606",130,2196534521928.73',
        "blank_value": '40,40100185,"040012","202606",130,""',
    }

    def transform(lines: list[str]) -> list[str]:
        if case == "missing_target_row":
            return [line for line in lines if line != BASE_LOANS_LINE]
        replacement = replacements[case]
        return [replacement if line == BASE_LOANS_LINE else line for line in lines]

    corrupted = _rewrite_csv(base, transform)
    assert corrupted != base
    return corrupted


def _db_clock(database_url: str) -> datetime:
    now = _scalar(database_url, "select clock_timestamp()")
    assert isinstance(now, datetime)
    return now


def _tick_after(database_url: str, previous: datetime) -> datetime:
    """Wait until the database clock advances strictly past ``previous``."""
    while True:
        now = _db_clock(database_url)
        if now > previous:
            return now
        time.sleep(0.002)


def _narrow_fact_values(rows: list[tuple[object, ...]]) -> list[tuple[int, Decimal]]:
    result: list[tuple[int, Decimal]] = []
    for fact_id, value in rows:
        assert type(fact_id) is int and isinstance(value, Decimal)
        result.append((fact_id, value))
    return result


def _observed_target_as_of(database_url: str, cutoff: datetime) -> list[tuple[int, Decimal]]:
    return _narrow_fact_values(
        _rows(
            database_url,
            """
            select f.reported_fact_id, f.parsed_value
            from serving.observed_facts_as_of(%s) as f
            join registry.regulatory_registrations as reg
              on reg.regulatory_registration_id = f.regulatory_registration_id
            join registry.regulatory_concepts as rc
              on rc.regulatory_concept_id = f.regulatory_concept_id
            join registry.reporting_scopes as rs
              on rs.reporting_scope_id = f.reporting_scope_id
            where reg.registration_code = '040012'
              and rc.external_code = '40100185'
              and rs.scope_code = 'individual_legal_entity'
              and f.period_end = date '2026-06-30'
            order by f.reported_fact_id
            """,
            (cutoff,),
        )
    )


def _publishable_target_as_of(database_url: str, cutoff: datetime) -> list[tuple[int, Decimal]]:
    return _narrow_fact_values(
        _rows(
            database_url,
            """
            select f.reported_fact_id, f.parsed_value
            from serving.publishable_facts_as_of(%s) as f
            join registry.regulatory_registrations as reg
              on reg.regulatory_registration_id = f.regulatory_registration_id
            join registry.regulatory_concepts as rc
              on rc.regulatory_concept_id = f.regulatory_concept_id
            join registry.reporting_scopes as rs
              on rs.reporting_scope_id = f.reporting_scope_id
            where reg.registration_code = '040012'
              and rc.external_code = '40100185'
              and rs.scope_code = 'individual_legal_entity'
              and f.period_end = date '2026-06-30'
            order by f.reported_fact_id
            """,
            (cutoff,),
        )
    )


def _current_target(database_url: str, *, publishable: bool) -> list[tuple[int, Decimal]]:
    view = "serving.current_publishable_facts" if publishable else "serving.current_observed_facts"
    return _narrow_fact_values(
        _rows(
            database_url,
            f"""
            select f.reported_fact_id, f.parsed_value
            from {view} as f
            join registry.regulatory_registrations as reg
              on reg.regulatory_registration_id = f.regulatory_registration_id
            join registry.regulatory_concepts as rc
              on rc.regulatory_concept_id = f.regulatory_concept_id
            join registry.reporting_scopes as rs
              on rs.reporting_scope_id = f.reporting_scope_id
            where reg.registration_code = '040012'
              and rc.external_code = '40100185'
              and rs.scope_code = 'individual_legal_entity'
              and f.period_end = date '2026-06-30'
            order by f.reported_fact_id
            """,
        )
    )


def _successor_of(database_url: str, predecessor_id: int) -> int:
    fact_id = _scalar(
        database_url,
        "select reported_fact_id from reported.reported_facts "
        "where predecessor_reported_fact_id = %s",
        (predecessor_id,),
    )
    assert type(fact_id) is int
    return fact_id


def _head_decision_id(database_url: str, fact_id: int) -> int:
    decision_id = _scalar(
        database_url,
        "select review_decision_id from audit.review_decisions "
        "where reported_fact_id = %s order by review_decision_id desc limit 1",
        (fact_id,),
    )
    assert type(decision_id) is int
    return decision_id


def _bundle_with_second_bank() -> ConfigBundle:
    def edit(documents: dict[str, Any]) -> None:
        institutions = documents["institutions"]["institutions"]
        template = deepcopy(institutions[0])
        template["code"] = "hsbc_mexico"
        template["canonical_label"] = "HSBC Mexico"
        reg = deepcopy(template["registrations"][0])
        reg["registration_code"] = "040021"
        reg["valid_from"] = date(2026, 1, 1)
        template["registrations"] = (reg,)
        alias = deepcopy(template["aliases"][0])
        alias["value"] = "HSBC Mexico"
        template["aliases"] = (alias,)
        template["cohorts"] = ()
        documents["institutions"]["institutions"] = (*institutions, template)

    return _edited_bundle(edit)


def _insert_sql_successor(
    connection: psycopg.Connection[tuple[object, ...]],
    *,
    predecessor_id: int,
    supersession_reason: str,
    registration_id: UUID | None = None,
    identity_definition_hash: str | None = None,
    parser_version: str | None = None,
    unit_code: str | None = None,
    raw_value: str | None = None,
    parsed_value: Decimal | None = None,
) -> int:
    """Insert a successor reported fact and its audited run as ``service_role``."""
    with connection.transaction():
        connection.execute("set local role service_role")
        run_row = connection.execute(
            """
            insert into audit.ingestion_runs (
                source_id,
                source_definition_version,
                trigger_kind,
                parameters,
                parser_implementation_key,
                parser_implementation_version,
                identity_definition_hash,
                git_sha
            )
            select
                source_id,
                source_definition_version,
                'test',
                '{}'::jsonb,
                parser_implementation_key,
                coalesce(%s::text, parser_implementation_version),
                coalesce(%s::text, identity_definition_hash),
                %s
            from reported.reported_facts
            where reported_fact_id = %s
            returning ingestion_run_id
            """,
            (parser_version, identity_definition_hash, GIT_SHA, predecessor_id),
        ).fetchone()
        assert run_row is not None and isinstance(run_row[0], UUID)
        run_id = run_row[0]
        connection.execute(
            "update audit.ingestion_runs set status = 'running' where ingestion_run_id = %s",
            (run_id,),
        )
        fact_row = connection.execute(
            """
            insert into reported.reported_facts (
                regulatory_registration_id,
                regulator_id,
                regulatory_concept_id,
                source_id,
                reporting_scope_id,
                source_artifact_id,
                source_release_id,
                ingestion_run_id,
                source_definition_version,
                parser_implementation_key,
                parser_implementation_version,
                identity_definition_hash,
                period_kind,
                period_start,
                period_end,
                unit_code,
                dimensions,
                raw_value,
                parsed_value,
                raw_label,
                locator_kind,
                source_locator,
                first_observed_at,
                predecessor_reported_fact_id,
                supersession_reason
            )
            select
                coalesce(%s::uuid, regulatory_registration_id),
                regulator_id,
                regulatory_concept_id,
                source_id,
                reporting_scope_id,
                source_artifact_id,
                source_release_id,
                %s,
                source_definition_version,
                parser_implementation_key,
                coalesce(%s::text, parser_implementation_version),
                coalesce(%s::text, identity_definition_hash),
                period_kind,
                period_start,
                period_end,
                coalesce(%s::text, unit_code),
                dimensions,
                coalesce(%s::text, raw_value),
                coalesce(%s::numeric, parsed_value),
                raw_label,
                locator_kind,
                source_locator,
                clock_timestamp(),
                reported_fact_id,
                %s
            from reported.reported_facts
            where reported_fact_id = %s
            returning reported_fact_id
            """,
            (
                registration_id,
                run_id,
                parser_version,
                identity_definition_hash,
                unit_code,
                raw_value,
                parsed_value,
                supersession_reason,
                predecessor_id,
            ),
        ).fetchone()
        assert fact_row is not None and type(fact_row[0]) is int
        connection.execute(
            "update audit.ingestion_runs set status = 'succeeded' where ingestion_run_id = %s",
            (run_id,),
        )
        return fact_row[0]


def test_review_timeline_as_of_history_is_immutable(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    """As-of observed and publishable queries replay every review step without drift."""
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        t_before_a = _db_clock(migrated_database_url)

        obs_a = _tick_after(migrated_database_url, t_before_a)
        first = ingest_regulatory_slice(
            connection,
            _build_outcome(source, observed_at=obs_a),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        assert (first.status, first.facts_inserted, first.facts_accepted) == ("succeeded", 72, 72)
        fact_a = _loans_fact(migrated_database_url)
        t_a_accepted = _db_clock(migrated_database_url)

        obs_b = _tick_after(migrated_database_url, t_a_accepted)
        second = ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=_replace_loans_value(REVISED_B_RAW),
                observed_at=obs_b,
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        assert (second.status, second.facts_inserted, second.facts_pending) == ("succeeded", 1, 1)
        fact_b = _successor_of(migrated_database_url, fact_a)
        t_b_observed = _db_clock(migrated_database_url)

        _tick_after(migrated_database_url, t_b_observed)
        accept_b = record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Verified revision B against source.",
            expected_head_decision_id=None,
        )
        t_b_accepted = _db_clock(migrated_database_url)

        _tick_after(migrated_database_url, t_b_accepted)
        revoke_b = record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="REVOKE",
            actor_key="analyst_two",
            reason="Rechecking revision B.",
            expected_head_decision_id=accept_b,
        )
        t_b_revoked = _db_clock(migrated_database_url)

        _tick_after(migrated_database_url, t_b_revoked)
        reaccept_b = record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Confirmed revision B after recheck.",
            expected_head_decision_id=revoke_b,
        )
        t_b_reaccepted = _db_clock(migrated_database_url)

    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from serving.observed_facts_as_of(%s)",
            (t_before_a,),
        )
        == 0
    )
    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from serving.publishable_facts_as_of(%s)",
            (t_before_a,),
        )
        == 0
    )
    assert _observed_target_as_of(migrated_database_url, t_before_a) == []
    assert _publishable_target_as_of(migrated_database_url, t_before_a) == []

    assert _observed_target_as_of(migrated_database_url, t_a_accepted) == [
        (fact_a, BASE_LOANS_VALUE)
    ]
    assert _publishable_target_as_of(migrated_database_url, t_a_accepted) == [
        (fact_a, BASE_LOANS_VALUE)
    ]

    assert _observed_target_as_of(migrated_database_url, t_b_observed) == [
        (fact_b, REVISED_B_VALUE)
    ]
    assert _publishable_target_as_of(migrated_database_url, t_b_observed) == [
        (fact_a, BASE_LOANS_VALUE)
    ]

    assert _observed_target_as_of(migrated_database_url, t_b_accepted) == [
        (fact_b, REVISED_B_VALUE)
    ]
    assert _publishable_target_as_of(migrated_database_url, t_b_accepted) == [
        (fact_b, REVISED_B_VALUE)
    ]

    assert _observed_target_as_of(migrated_database_url, t_b_revoked) == [
        (fact_b, REVISED_B_VALUE)
    ]
    assert _publishable_target_as_of(migrated_database_url, t_b_revoked) == [
        (fact_a, BASE_LOANS_VALUE)
    ]

    assert _observed_target_as_of(migrated_database_url, t_b_reaccepted) == [
        (fact_b, REVISED_B_VALUE)
    ]
    assert _publishable_target_as_of(migrated_database_url, t_b_reaccepted) == [
        (fact_b, REVISED_B_VALUE)
    ]

    assert _rows(
        migrated_database_url,
        "select review_decision_id, decision, corrects_review_decision_id "
        "from audit.review_decisions where reported_fact_id = %s order by review_decision_id",
        (fact_b,),
    ) == [
        (accept_b, "ACCEPT", None),
        (revoke_b, "REVOKE", accept_b),
        (reaccept_b, "ACCEPT", revoke_b),
    ]


def test_rejected_revision_never_displaces_a_and_successor_c_waits_for_accept(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    """Rejecting B preserves A, and C on top of B publishes only after its own ACCEPT."""
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        fact_a = _loans_fact(migrated_database_url)

        rep_b = ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=_replace_loans_value(REVISED_B_RAW),
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        assert (
            rep_b.status,
            rep_b.facts_inserted,
            rep_b.facts_pending,
            rep_b.facts_unchanged,
        ) == ("succeeded", 1, 1, 71)
        fact_b = _successor_of(migrated_database_url, fact_a)

        record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="REJECT",
            actor_key="analyst_one",
            reason="Rejected erroneous revision B.",
            expected_head_decision_id=None,
        )
        assert list_open_issues(connection) == []
        assert _current_target(migrated_database_url, publishable=False) == [
            (fact_b, REVISED_B_VALUE)
        ]
        assert _current_target(migrated_database_url, publishable=True) == [
            (fact_a, BASE_LOANS_VALUE)
        ]

        rep_c = ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=_replace_loans_value(REVISED_C_RAW),
                observed_at=OBSERVED_AT + timedelta(days=2),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        assert (
            rep_c.status,
            rep_c.facts_inserted,
            rep_c.facts_pending,
            rep_c.facts_unchanged,
        ) == ("succeeded", 1, 1, 71)
        fact_c = _successor_of(migrated_database_url, fact_b)
        assert _rows(
            migrated_database_url,
            "select predecessor_reported_fact_id, supersession_reason "
            "from reported.reported_facts where reported_fact_id = %s",
            (fact_c,),
        ) == [(fact_b, "SOURCE_REVISION")]
        open_before_c_accept = list_open_issues(connection)
        assert [
            (item.severity, item.code, item.reported_fact_id) for item in open_before_c_accept
        ] == [("REVIEW", "source_revision", fact_c)]
        assert _current_target(migrated_database_url, publishable=False) == [
            (fact_c, REVISED_C_VALUE)
        ]
        assert _current_target(migrated_database_url, publishable=True) == [
            (fact_a, BASE_LOANS_VALUE)
        ]

        record_human_decision(
            connection,
            reported_fact_id=fact_c,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Verified revision C against source.",
            expected_head_decision_id=None,
        )
        assert list_open_issues(connection) == []

    assert _current_target(migrated_database_url, publishable=False) == [(fact_c, REVISED_C_VALUE)]
    assert _current_target(migrated_database_url, publishable=True) == [(fact_c, REVISED_C_VALUE)]
    assert _rows(
        migrated_database_url,
        "select o.reported_fact_id, o.canonical_value from semantic.canonical_observations_v1 o "
        "join registry.institutions i using (institution_id) "
        "where i.institution_code = 'bbva_mexico' and o.concept_code = 'gross_loans' "
        "and o.period_end = date '2026-06-30'",
    ) == [(fact_c, REVISED_C_VALUE)]


def test_metrics_follow_review_timeline_and_keep_stored_rows_immutable(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Metric runs track review transitions, reuse prior observations, and never mutate rows."""
    bundle, source = _bundle_and_source()
    all_observations = (
        "select metric_observation_id, metric_definition_version_id, reporting_scope_id, "
        "institution_id, period_end, metric_value, comparability, input_set_hash, "
        "calculation_run_id, calculated_at, predecessor_metric_observation_id "
        "from metrics.metric_observations order by metric_observation_id"
    )
    all_inputs = (
        "select metric_observation_id, input_role, input_ordinal, reported_fact_id, "
        "concept_mapping_version_id from metrics.metric_observation_inputs "
        "order by metric_observation_id, input_role, input_ordinal"
    )
    bbva_june_obs = (
        "select o.metric_observation_id, o.metric_value, o.predecessor_metric_observation_id, "
        "o.calculation_run_id from metrics.metric_observations o "
        "join registry.institutions i using (institution_id) "
        "where i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30' "
        "order by o.metric_observation_id"
    )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        fact_a = _loans_fact(migrated_database_url)

        run_a = calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")
        assert (run_a.status, run_a.created, run_a.reused, run_a.skipped) == (
            "succeeded",
            12,
            0,
            (),
        )
        obs_rows_a = _rows(migrated_database_url, bbva_june_obs)
        assert len(obs_rows_a) == 1
        obs_a_id = obs_rows_a[0][0]
        assert type(obs_a_id) is int
        assert obs_rows_a == [(obs_a_id, BASE_RATIO_VALUE, None, run_a.calculation_run_id)]
        obs_snap_1 = _rows(migrated_database_url, all_observations)
        inp_snap_1 = _rows(migrated_database_url, all_inputs)
        assert (len(obs_snap_1), len(inp_snap_1)) == (12, 24)

        ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=_replace_loans_value(REVISED_B_RAW),
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        fact_b = _successor_of(migrated_database_url, fact_a)

        run_b_pending = calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")
        assert (
            run_b_pending.status,
            run_b_pending.created,
            run_b_pending.reused,
            run_b_pending.skipped,
        ) == ("no_change", 0, 12, ())
        assert _rows(migrated_database_url, all_observations) == obs_snap_1
        assert _rows(migrated_database_url, all_inputs) == inp_snap_1

        record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Verified revision B.",
            expected_head_decision_id=None,
        )
        run_b_accepted = calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")
        assert (
            run_b_accepted.status,
            run_b_accepted.created,
            run_b_accepted.reused,
            run_b_accepted.skipped,
        ) == ("succeeded", 1, 11, ())
        obs_snap_3 = _rows(migrated_database_url, all_observations)
        inp_snap_3 = _rows(migrated_database_url, all_inputs)
        assert (len(obs_snap_3), len(inp_snap_3)) == (13, 26)
        assert obs_snap_3[:12] == obs_snap_1
        assert inp_snap_3[:24] == inp_snap_1

        obs_rows_b = _rows(migrated_database_url, bbva_june_obs)
        assert len(obs_rows_b) == 2
        obs_b_id = obs_rows_b[1][0]
        assert type(obs_b_id) is int
        assert obs_rows_b == [
            (obs_a_id, BASE_RATIO_VALUE, None, run_a.calculation_run_id),
            (obs_b_id, REVISED_B_RATIO_VALUE, obs_a_id, run_b_accepted.calculation_run_id),
        ]
        assert _scalar(
            migrated_database_url,
            "select reported_fact_id from metrics.metric_observation_inputs "
            "where metric_observation_id = %s and input_role = 'numerator'",
            (obs_b_id,),
        ) == fact_b

        flag_fact(
            connection,
            reported_fact_id=fact_b,
            severity="REVIEW",
            code="suspected_error",
            actor_key="analyst_two",
            reason="Rechecking revision B.",
        )
        revoke_b = _head_decision_id(migrated_database_url, fact_b)
        run_b_revoked = calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")
        assert (
            run_b_revoked.status,
            run_b_revoked.created,
            run_b_revoked.reused,
            run_b_revoked.skipped,
        ) == ("no_change", 0, 12, ())
        assert _rows(migrated_database_url, all_observations) == obs_snap_3
        assert _rows(migrated_database_url, all_inputs) == inp_snap_3

        record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Confirmed revision B after review.",
            expected_head_decision_id=revoke_b,
        )
        assert list_open_issues(connection) == []
        run_b_reaccepted = calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")
        assert (
            run_b_reaccepted.status,
            run_b_reaccepted.created,
            run_b_reaccepted.reused,
            run_b_reaccepted.skipped,
        ) == ("no_change", 0, 12, ())
        assert _rows(migrated_database_url, all_observations) == obs_snap_3
        assert _rows(migrated_database_url, all_inputs) == inp_snap_3

    run_summary = {
        row[0]: (row[1], row[2])
        for row in _rows(
            migrated_database_url,
            "select calculation_run_id, status, observations_created_count "
            "from metrics.calculation_runs",
        )
    }
    assert run_summary == {
        run_a.calculation_run_id: ("succeeded", 12),
        run_b_pending.calculation_run_id: ("no_change", 0),
        run_b_accepted.calculation_run_id: ("succeeded", 1),
        run_b_revoked.calculation_run_id: ("no_change", 0),
        run_b_reaccepted.calculation_run_id: ("no_change", 0),
    }


@pytest.mark.parametrize(
    ("case", "expected_code"),
    [
        ("unknown_saldo", "source_row_invalid"),
        ("unknown_concept", "source_catalog_join_failed"),
        ("unknown_institution", "source_catalog_join_failed"),
        ("missing_target_row", "source_slice_incomplete"),
        ("blank_value", "source_slice_incomplete"),
    ],
)
def test_bad_source_package_stores_no_fact_blocks_and_preserves_prior_data(
    migrated_database_url: str,
    store: LocalArtifactStore,
    case: str,
    expected_code: str,
) -> None:
    """Bad packages fail with a run BLOCKER and zero facts; good runs succeed and stay intact."""
    bundle, source = _bundle_and_source()
    base = _base_csv()
    bad_first_csv = _corrupt_csv(base, case)
    alt_base = _rewrite_csv(
        base,
        lambda lines: [ALT_DISTRACTOR_LINE if line == DISTRACTOR_LINE else line for line in lines],
    )
    bad_second_csv = _corrupt_csv(alt_base, case)

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)

        with pytest.raises(RegulatorySliceError) as first_error:
            ingest_regulatory_slice(
                connection,
                _build_outcome(source, historical_csv=bad_first_csv, observed_at=OBSERVED_AT),
                store,
                source=source,
                git_sha=GIT_SHA,
            )
        assert first_error.value.code == expected_code

        first_runs = _rows(
            migrated_database_url,
            "select ingestion_run_id, status, error_code from audit.ingestion_runs",
        )
        assert len(first_runs) == 1
        first_run_id = first_runs[0][0]
        assert isinstance(first_run_id, UUID)
        assert first_runs[0][1:] == ("failed", expected_code)
        assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0
        assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 0
        first_issues = list_open_issues(connection)
        assert [
            (item.severity, item.code, item.ingestion_run_id) for item in first_issues
        ] == [("BLOCKER", expected_code, first_run_id)]

        good_report = ingest_regulatory_slice(
            connection,
            _build_outcome(source, observed_at=OBSERVED_AT + timedelta(days=1)),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        assert (
            good_report.status,
            good_report.facts_inserted,
            good_report.facts_accepted,
            good_report.facts_pending,
            good_report.facts_unchanged,
        ) == ("succeeded", 72, 72, 0, 0)
        assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72
        assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 72
        publishable_before = _rows(
            migrated_database_url,
            "select reported_fact_id, parsed_value "
            "from serving.current_publishable_facts order by reported_fact_id",
        )
        assert len(publishable_before) == 72

        with pytest.raises(RegulatorySliceError) as second_error:
            ingest_regulatory_slice(
                connection,
                _build_outcome(
                    source,
                    historical_csv=bad_second_csv,
                    observed_at=OBSERVED_AT + timedelta(days=2),
                ),
                store,
                source=source,
                git_sha=GIT_SHA,
            )
        assert second_error.value.code == expected_code

        latest_runs = _rows(
            migrated_database_url,
            "select ingestion_run_id, status, error_code "
            "from audit.ingestion_runs where ingestion_run_id not in (%s, %s)",
            (first_run_id, good_report.ingestion_run_id),
        )
        assert len(latest_runs) == 1
        second_run_id = latest_runs[0][0]
        assert isinstance(second_run_id, UUID)
        assert latest_runs[0][1:] == ("failed", expected_code)
        assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72
        assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 72
        second_run_issues = [
            item
            for item in list_open_issues(connection)
            if item.ingestion_run_id == second_run_id
        ]
        assert [(item.severity, item.code) for item in second_run_issues] == [
            ("BLOCKER", expected_code)
        ]

    publishable_after = _rows(
        migrated_database_url,
        "select reported_fact_id, parsed_value "
        "from serving.current_publishable_facts order by reported_fact_id",
    )
    assert publishable_after == publishable_before


def test_identity_correction_transfers_publication_only_after_accept(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    """An IDENTITY_CORRECTION successor stays pending until ACCEPT moves publication."""
    _, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _bundle_with_second_bank())
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        fact_a = _loans_fact(migrated_database_url)
        old_reg_id = _scalar(
            migrated_database_url,
            "select regulatory_registration_id from registry.regulatory_registrations "
            "where registration_code = '040012'",
        )
        new_reg_id = _scalar(
            migrated_database_url,
            "select regulatory_registration_id from registry.regulatory_registrations "
            "where registration_code = '040021'",
        )
        assert isinstance(old_reg_id, UUID) and isinstance(new_reg_id, UUID)

        old_identity_hash = _scalar(
            migrated_database_url,
            "select identity_definition_hash from reported.reported_facts "
            "where reported_fact_id = %s",
            (fact_a,),
        )
        new_identity_hash = "b" * 64
        assert old_identity_hash != new_identity_hash

        fact_ic = _insert_sql_successor(
            connection,
            predecessor_id=fact_a,
            supersession_reason="IDENTITY_CORRECTION",
            registration_id=new_reg_id,
            identity_definition_hash=new_identity_hash,
        )

        publishable_for_reg = (
            "select f.reported_fact_id, f.parsed_value "
            "from serving.current_publishable_facts as f "
            "join registry.regulatory_concepts as rc "
            "  on rc.regulatory_concept_id = f.regulatory_concept_id "
            "join registry.reporting_scopes as rs "
            "  on rs.reporting_scope_id = f.reporting_scope_id "
            "where f.regulatory_registration_id = %s "
            "  and rc.external_code = '40100185' "
            "  and rs.scope_code = 'individual_legal_entity' "
            "  and f.period_end = date '2026-06-30'"
        )
        assert _rows(
            migrated_database_url,
            "select reported_fact_id, regulatory_registration_id "
            "from serving.current_observed_facts where lineage_root_reported_fact_id = %s",
            (fact_a,),
        ) == [(fact_ic, new_reg_id)]
        assert _rows(migrated_database_url, publishable_for_reg, (old_reg_id,)) == [
            (fact_a, BASE_LOANS_VALUE)
        ]
        assert _rows(migrated_database_url, publishable_for_reg, (new_reg_id,)) == []

        record_human_decision(
            connection,
            reported_fact_id=fact_ic,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Confirmed registration reassignment.",
            expected_head_decision_id=None,
        )

    assert _rows(migrated_database_url, publishable_for_reg, (old_reg_id,)) == []
    assert _rows(migrated_database_url, publishable_for_reg, (new_reg_id,)) == [
        (fact_ic, BASE_LOANS_VALUE)
    ]
    assert _rows(
        migrated_database_url,
        "select i.institution_code, o.reported_fact_id, o.canonical_value "
        "from semantic.canonical_observations_v1 as o "
        "join registry.institutions as i using (institution_id) "
        "where o.concept_code = 'gross_loans' and o.period_end = date '2026-06-30' "
        "and i.institution_code in ('bbva_mexico', 'hsbc_mexico') "
        "order by i.institution_code",
    ) == [("hsbc_mexico", fact_ic, BASE_LOANS_VALUE)]


def test_competing_accepted_siblings_publish_nothing_and_metric_reports_missing_input(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Two accepted sibling successors fail closed in serving and trigger missing_input."""
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        fact_a = _loans_fact(migrated_database_url)

        ingest_regulatory_slice(
            connection,
            _build_outcome(
                source,
                historical_csv=_replace_loans_value(REVISED_B_RAW),
                observed_at=OBSERVED_AT + timedelta(days=1),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
        )
        sibling_1 = _successor_of(migrated_database_url, fact_a)
        sibling_2 = _insert_sql_successor(
            connection,
            predecessor_id=fact_a,
            supersession_reason="EXTRACTION_CORRECTION",
            parser_version="2",
            raw_value=REVISED_C_RAW,
            parsed_value=REVISED_C_VALUE,
        )

        record_human_decision(
            connection,
            reported_fact_id=sibling_1,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Accepted source revision branch.",
            expected_head_decision_id=None,
        )
        record_human_decision(
            connection,
            reported_fact_id=sibling_2,
            decision="ACCEPT",
            actor_key="analyst_two",
            reason="Accepted extraction correction branch.",
            expected_head_decision_id=None,
        )

    assert _rows(
        migrated_database_url,
        "select reported_fact_id from serving.current_observed_facts "
        "where lineage_root_reported_fact_id = %s order by reported_fact_id",
        (fact_a,),
    ) == [(sibling_1,), (sibling_2,)]
    assert (
        _rows(
            migrated_database_url,
            "select reported_fact_id from serving.current_publishable_facts "
            "where lineage_root_reported_fact_id = %s",
            (fact_a,),
        )
        == []
    )
    assert (
        _scalar(migrated_database_url, "select count(*) from serving.current_publishable_facts")
        == 71
    )

    report = _calculate(migrated_database_url, metric)
    assert (report.status, report.created, report.reused) == ("succeeded", 11, 0)
    assert report.skipped == (SkippedMetric("bbva_mexico", date(2026, 6, 30), "missing_input"),)
    assert (
        _rows(
            migrated_database_url,
            "select o.metric_observation_id from metrics.metric_observations o "
            "join registry.institutions i using (institution_id) "
            "where i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30'",
        )
        == []
    )
    with psycopg.connect(migrated_database_url) as connection:
        issues = list_open_issues(connection)
    assert [(item.severity, item.code, item.calculation_run_id) for item in issues] == [
        ("WARNING", "missing_input", report.calculation_run_id)
    ]
    assert issues[0].details == {
        "metric_code": "loans_to_deposits",
        "institution_code": "bbva_mexico",
        "period_end": "2026-06-30",
    }


def test_non_canonical_unit_produces_no_canonical_observation_and_no_metric(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """A publishable fact whose unit differs from the canonical unit yields no metric."""
    _ingest(migrated_database_url, store)
    fact_a = _loans_fact(migrated_database_url)

    with psycopg.connect(migrated_database_url) as connection:
        with connection.transaction():
            connection.execute("set local role service_role")
            connection.execute(
                "insert into registry.measurement_units "
                "(unit_code, dimension, currency_code, multiplier) "
                "values ('MXN_THOUSANDS', 'currency', 'MXN', 1000)"
            )
        fact_unit = _insert_sql_successor(
            connection,
            predecessor_id=fact_a,
            supersession_reason="EXTRACTION_CORRECTION",
            parser_version="2",
            unit_code="MXN_THOUSANDS",
        )
        record_human_decision(
            connection,
            reported_fact_id=fact_unit,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Accepted fact reported in thousands of MXN.",
            expected_head_decision_id=None,
        )

    assert _rows(
        migrated_database_url,
        "select reported_fact_id, unit_code from serving.current_publishable_facts "
        "where lineage_root_reported_fact_id = %s",
        (fact_a,),
    ) == [(fact_unit, "MXN_THOUSANDS")]
    assert (
        _rows(
            migrated_database_url,
            "select o.reported_fact_id from semantic.canonical_observations_v1 as o "
            "join registry.institutions as i using (institution_id) "
            "where i.institution_code = 'bbva_mexico' and o.concept_code = 'gross_loans' "
            "and o.period_end = date '2026-06-30'",
        )
        == []
    )
    assert (
        _scalar(migrated_database_url, "select count(*) from semantic.canonical_observations_v1")
        == 35
    )

    report = _calculate(migrated_database_url, metric)
    assert (report.status, report.created, report.reused) == ("succeeded", 11, 0)
    assert report.skipped == (SkippedMetric("bbva_mexico", date(2026, 6, 30), "missing_input"),)
    assert (
        _rows(
            migrated_database_url,
            "select o.metric_observation_id from metrics.metric_observations o "
            "join registry.institutions i using (institution_id) "
            "where i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30'",
        )
        == []
    )


def test_full_flow_idempotency_keeps_all_counts_stable_except_runs(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Repeating publish, ingest, and calculate leaves all non-run tables unchanged."""
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)
    expected_stable_counts: dict[str, int] = {
        "evidence.regulators": 1,
        "evidence.sources": 3,
        "evidence.source_definition_versions": 3,
        "evidence.source_releases": 1,
        "evidence.source_artifacts": 3,
        "registry.measurement_units": 2,
        "registry.reporting_scopes": 2,
        "registry.reporting_scope_versions": 2,
        "registry.institutions": 5,
        "registry.institution_definition_versions": 5,
        "registry.regulatory_registrations": 5,
        "registry.institution_aliases": 5,
        "registry.institution_cohorts": 0,
        "registry.regulatory_concepts": 7,
        "registry.regulatory_concept_scopes": 14,
        "semantic.canonical_concepts": 7,
        "semantic.canonical_concept_versions": 7,
        "semantic.canonical_concept_version_scopes": 7,
        "semantic.concept_mappings": 7,
        "semantic.concept_mapping_versions": 7,
        "metrics.metric_definitions": 8,
        "metrics.metric_definition_versions": 8,
        "metrics.metric_definition_version_inputs": 62,
        "reported.reported_facts": 72,
        "audit.review_decisions": 72,
        "audit.quality_issues": 0,
        "audit.quality_issue_resolutions": 0,
        "metrics.metric_observations": 12,
        "metrics.metric_observation_inputs": 24,
    }

    def snapshot_counts() -> dict[str, int]:
        counts: dict[str, int] = {}
        for table in expected_stable_counts:
            value = _scalar(migrated_database_url, f"select count(*) from {table}")
            assert type(value) is int
            counts[table] = value
        return counts

    with psycopg.connect(migrated_database_url) as connection:
        for pass_number in (1, 2, 3):
            pub = publish_definitions(connection, bundle, git_sha=GIT_SHA)
            ing = ingest_regulatory_slice(
                connection, outcome, store, source=source, git_sha=GIT_SHA
            )
            calc = calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")

            if pass_number == 1:
                assert pub == PublishReport(inserted=39, reused=0)
                assert (
                    ing.status,
                    ing.facts_inserted,
                    ing.facts_accepted,
                    ing.facts_pending,
                    ing.facts_unchanged,
                ) == ("succeeded", 72, 72, 0, 0)
                assert (calc.status, calc.created, calc.reused, calc.skipped) == (
                    "succeeded",
                    12,
                    0,
                    (),
                )
            else:
                assert pub == PublishReport(inserted=0, reused=39)
                assert (
                    ing.status,
                    ing.facts_inserted,
                    ing.facts_accepted,
                    ing.facts_pending,
                    ing.facts_unchanged,
                ) == ("no_change", 0, 0, 0, 72)
                assert (calc.status, calc.created, calc.reused, calc.skipped) == (
                    "no_change",
                    0,
                    12,
                    (),
                )

            assert snapshot_counts() == expected_stable_counts
            assert (
                _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs")
                == pass_number
            )
            assert (
                _scalar(
                    migrated_database_url,
                    "select count(*) from audit.ingestion_run_artifacts",
                )
                == pass_number * 3
            )
            assert (
                _scalar(migrated_database_url, "select count(*) from metrics.calculation_runs")
                == pass_number
            )


def test_mid_insert_database_failure_rolls_back_completely_and_rerun_succeeds(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    """A failure on the Nth fact leaves zero facts and decisions; rerun succeeds completely."""
    bundle, source = _bundle_and_source()
    outcome = _build_outcome(source)

    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute(
            """
            create function reported.fail_on_tenth_fact()
            returns trigger
            language plpgsql
            as $$
            begin
                if (select count(*) from reported.reported_facts) >= 9 then
                    raise exception 'simulated mid-slice insert failure';
                end if;
                return new;
            end;
            $$
            """
        )
        admin.execute(
            """
            create trigger test_fail_on_tenth_fact
            before insert on reported.reported_facts
            for each row execute function reported.fail_on_tenth_fact()
            """
        )

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        with pytest.raises(RegulatorySliceError) as raised:
            ingest_regulatory_slice(connection, outcome, store, source=source, git_sha=GIT_SHA)

    assert raised.value.code == "database_failed"
    assert "SQLSTATE P0001" in str(raised.value)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 0
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 0
    assert (
        _scalar(migrated_database_url, "select count(*) from serving.current_observed_facts") == 0
    )
    assert (
        _scalar(migrated_database_url, "select count(*) from serving.current_publishable_facts")
        == 0
    )
    assert _rows(
        migrated_database_url,
        "select status, error_code from audit.ingestion_runs",
    ) == [("failed", "database_failed")]
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_releases") == 1
    assert _scalar(migrated_database_url, "select count(*) from evidence.source_artifacts") == 3

    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute("drop trigger test_fail_on_tenth_fact on reported.reported_facts")
        admin.execute("drop function reported.fail_on_tenth_fact()")

    with psycopg.connect(migrated_database_url) as connection:
        report = ingest_regulatory_slice(
            connection, outcome, store, source=source, git_sha=GIT_SHA
        )

    assert (
        report.status,
        report.facts_inserted,
        report.facts_accepted,
        report.facts_pending,
        report.facts_unchanged,
    ) == ("succeeded", 72, 72, 0, 0)
    assert _scalar(migrated_database_url, "select count(*) from reported.reported_facts") == 72
    assert _scalar(migrated_database_url, "select count(*) from audit.review_decisions") == 72
    assert (
        _scalar(migrated_database_url, "select count(*) from serving.current_publishable_facts")
        == 72
    )
    assert (
        _scalar(migrated_database_url, "select count(*) from semantic.canonical_observations_v1")
        == 36
    )
    assert _scalar(migrated_database_url, "select count(*) from audit.ingestion_runs") == 2
    assert _rows(
        migrated_database_url,
        "select status, error_code from audit.ingestion_runs where ingestion_run_id = %s",
        (report.ingestion_run_id,),
    ) == [("succeeded", None)]
    assert _rows(
        migrated_database_url,
        "select status, error_code from audit.ingestion_runs where ingestion_run_id <> %s",
        (report.ingestion_run_id,),
    ) == [("failed", "database_failed")]
