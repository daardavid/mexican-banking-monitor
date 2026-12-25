"""Exact arithmetic and audited runs of the first versioned metric."""

from __future__ import annotations

import inspect
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import psycopg
import pytest
from test_regulatory_slice import (
    FIXTURE_DIR,
    GIT_SHA,
    _build_outcome,
    _bundle_and_source,
    _publish,
    _rewrite_csv,
    _rows,
    _scalar,
)

from mx_bank_monitor.config.models import MetricDefinition
from mx_bank_monitor.domain.metric_engine import (
    METRIC_IMPLEMENTATIONS,
    MetricUndefinedError,
    round_half_even,
)
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.persistence import metric_runs
from mx_bank_monitor.persistence.metric_runs import MetricRunError, calculate_metric
from mx_bank_monitor.persistence.regulatory_slice import (
    ingest_regulatory_slice,
    record_human_decision,
)

# A changed implementation must come with a new metric definition version. Update both together.
REVIEWED_IMPLEMENTATIONS = {
    ("loans_to_deposits", 1): "46110b325f4d4c529309278e083d45f4bcee2b3139a60e7b0363862891a3e0c8"
}
SUMMARY = (
    "select count(*), count(distinct input_set_hash), count(predecessor_metric_observation_id) "
    "from metrics.metric_observations"
)


@pytest.mark.parametrize(
    ("value", "places", "expected"),
    [
        (Fraction(1, 3), 18, "0.333333333333333333"),
        (Fraction(2, 3), 18, "0.666666666666666667"),
        (Fraction(5, 1000), 2, "0.00"),
        (Fraction(15, 1000), 2, "0.02"),
        (Fraction(-15, 1000), 2, "-0.02"),
        (Fraction(10**30 + 1, 10**18), 18, "1000000000000.000000000000000001"),
        # Rounding first to 28 digits and then to 18 places would give ...000.
        (Fraction(5 * 10**20 + 1, 10**39), 18, "0.000000000000000001"),
    ],
)
def test_rounding_is_exact_and_happens_once(value: Fraction, places: int, expected: str) -> None:
    assert format(round_half_even(value, places), "f") == expected


@pytest.mark.parametrize("denominator", ["0", "-1"])
def test_loans_to_deposits_needs_positive_deposits(denominator: str) -> None:
    with pytest.raises(MetricUndefinedError, match="denominator_not_positive"):
        METRIC_IMPLEMENTATIONS["loans_to_deposits"](
            {"numerator": Decimal(1), "denominator": Decimal(denominator)}
        )


def test_implementation_changes_need_a_new_definition_version() -> None:
    bundle, _ = _bundle_and_source()
    current = {
        (item.code, item.definition_version): sha256(
            inspect.getsource(METRIC_IMPLEMENTATIONS[item.implementation_key or ""]).encode()
        ).hexdigest()
        for item in bundle.metrics.metrics
        if item.lifecycle.value == "active"
    }
    assert current == REVIEWED_IMPLEMENTATIONS


@pytest.fixture
def metric() -> MetricDefinition:
    return _bundle_and_source()[0].metrics.metrics[0]


@pytest.fixture
def store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path)


def _ingest(url: str, store: LocalArtifactStore, historical_csv: bytes | None = None) -> None:
    bundle, source = _bundle_and_source()
    with psycopg.connect(url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection,
            _build_outcome(source, historical_csv=historical_csv),
            store,
            source=source,
            git_sha=GIT_SHA,
        )


def _calculate(url: str, metric: MetricDefinition) -> metric_runs.MetricRunReport:
    with psycopg.connect(url) as connection:
        return calculate_metric(connection, metric, git_sha=GIT_SHA, purpose="test")


def _decide(url: str, fact_id: int, decision: str) -> None:
    head = _rows(
        url,
        "select review_decision_id from audit.review_decisions where reported_fact_id = %s "
        "order by review_decision_id desc limit 1",
        (fact_id,),
    )
    expected = head[0][0] if head else None
    assert expected is None or isinstance(expected, int)
    with psycopg.connect(url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=fact_id,
            decision=decision,
            actor_key="analyst_one",
            reason="Checked against the source.",
            expected_head_decision_id=expected,
        )


def _loans_fact(url: str) -> int:
    fact_id = _scalar(
        url,
        "select o.reported_fact_id from semantic.canonical_observations_v1 o "
        "join registry.institutions i using (institution_id) where i.institution_code = "
        "'bbva_mexico' and o.concept_code = 'gross_loans' and o.period_end = '2026-06-30'",
    )
    assert isinstance(fact_id, int)
    return fact_id


def test_first_run_stores_exact_values_with_lineage(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    report = _calculate(migrated_database_url, metric)

    assert (report.status, report.created, report.reused, report.skipped) == (
        "succeeded", 12, 0, ()
    )
    # 2196534521928.73 / 2227046642402.02, from the retained CNBV snapshot.
    assert _scalar(
        migrated_database_url,
        "select metric_value from metrics.metric_observations o "
        "join registry.institutions i using (institution_id) "
        "where i.institution_code = 'bbva_mexico' and o.period_end = '2026-06-30'",
    ) == Decimal("0.986299289879092689")
    rebuilt = _rows(
        migrated_database_url,
        "select o.metric_value, o.comparability, "
        "max(f.parsed_value) filter (where i.input_role = 'numerator'), "
        "max(f.parsed_value) filter (where i.input_role = 'denominator'), "
        "min(s.scope_code), max(s.scope_code), count(*) "
        "from metrics.metric_observations o "
        "join metrics.metric_observation_inputs i using (metric_observation_id) "
        "join reported.reported_facts f using (reported_fact_id) "
        "join registry.reporting_scopes s on s.reporting_scope_id = f.reporting_scope_id "
        "group by o.metric_observation_id",
    )
    assert len(rebuilt) == 12
    scope = "individual_legal_entity"
    for value, comparability, loans, deposits, first_scope, last_scope, inputs in rebuilt:
        assert isinstance(loans, Decimal) and isinstance(deposits, Decimal)
        assert value == round_half_even(Fraction(loans) / Fraction(deposits), 18)
        assert (comparability, first_scope, last_scope, inputs) == ("EXACT", scope, scope, 2)


def test_rerun_reuses_every_observation(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    _calculate(migrated_database_url, metric)
    report = _calculate(migrated_database_url, metric)

    assert (report.status, report.created, report.reused) == ("no_change", 0, 12)
    assert _rows(migrated_database_url, SUMMARY) == [(12, 12, 0)]
    assert _scalar(migrated_database_url, "select count(*) from metrics.calculation_runs") == 2


def test_accepted_revision_adds_a_successor_and_revocation_reuses_the_first(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    _calculate(migrated_database_url, metric)
    original = _loans_fact(migrated_database_url)
    raw = _scalar(
        migrated_database_url,
        "select raw_value from reported.reported_facts where reported_fact_id = %s",
        (original,),
    )
    assert isinstance(raw, str)

    def revise(rows: list[str]) -> list[str]:
        targets = [
            row for row in rows
            if raw in row and "40100185" in row and "202606" in row and "040012" in row
        ]
        first = next(row for row in targets if '"130"' in row or ",130," in row)
        return [row.replace(raw, "2000000000000.0") if row == first else row for row in rows]

    base = (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes()
    _ingest(migrated_database_url, store, _rewrite_csv(base, revise))
    assert _calculate(migrated_database_url, metric).status == "no_change"

    revision = _scalar(
        migrated_database_url,
        "select reported_fact_id from reported.reported_facts "
        "where predecessor_reported_fact_id = %s",
        (original,),
    )
    assert isinstance(revision, int)
    _decide(migrated_database_url, revision, "ACCEPT")
    accepted = _calculate(migrated_database_url, metric)
    assert (accepted.created, accepted.reused) == (1, 11)
    assert _rows(migrated_database_url, SUMMARY) == [(13, 13, 1)]

    _decide(migrated_database_url, revision, "REVOKE")
    revoked = _calculate(migrated_database_url, metric)
    assert (revoked.status, revoked.created, revoked.reused) == ("no_change", 0, 12)


def test_missing_input_is_skipped_and_recorded(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    _decide(migrated_database_url, _loans_fact(migrated_database_url), "REVOKE")
    report = _calculate(migrated_database_url, metric)

    assert (report.created, len(report.skipped)) == (11, 1)
    assert _scalar(
        migrated_database_url, "select parameters -> 'skipped' from metrics.calculation_runs"
    ) == [
        {
            "institution_code": "bbva_mexico",
            "period_end": "2026-06-30",
            "reason": "missing_input",
        }
    ]


def test_edited_definition_without_a_new_version_is_refused(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    edited = metric.model_copy(update={"methodology_description": "Another method."})
    with pytest.raises(MetricRunError, match="does not match the configuration"):
        _calculate(migrated_database_url, edited)
    assert _rows(
        migrated_database_url, "select status, error_code from metrics.calculation_runs"
    ) == [("failed", "definition_mismatch")]


def test_changed_implementation_is_a_determinism_error(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ingest(migrated_database_url, store)
    _calculate(migrated_database_url, metric)
    monkeypatch.setattr(
        metric_runs, "METRIC_IMPLEMENTATIONS", {"loans_to_deposits": lambda _: Fraction(1)}
    )
    with pytest.raises(MetricRunError, match="different value"):
        _calculate(migrated_database_url, metric)
    assert _rows(
        migrated_database_url,
        "select status, error_code from metrics.calculation_runs order by created_at",
    ) == [("succeeded", None), ("failed", "determinism_violation")]


def test_database_failure_stores_only_a_failed_run(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    _ingest(migrated_database_url, store)
    with psycopg.connect(migrated_database_url) as admin:
        admin.execute(
            "revoke insert (reported_fact_id) on metrics.metric_observation_inputs "
            "from service_role"
        )
    with pytest.raises(MetricRunError, match="SQLSTATE 42501"):
        _calculate(migrated_database_url, metric)
    assert _rows(migrated_database_url, SUMMARY) == [(0, 0, 0)]
    assert _rows(
        migrated_database_url, "select status, error_code from metrics.calculation_runs"
    ) == [("failed", "database_failed")]
