"""End-to-end tests for the serving query layer and public metrics table (ADR 0015)."""

from __future__ import annotations

import threading
import time
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest
from psycopg import errors, sql
from test_metric_engine import (
    _backfill_periods,
    _backfill_two_months,
    _calculate,
    _canonical_fact_id,
    _ingest,
    _loans_fact,
    _metric_by_code,
    _total_fact_id,
)
from test_phase7_scenarios import (
    BASE_RATIO_VALUE,
    REVISED_B_RATIO_VALUE,
    REVISED_B_RAW,
    REVISED_C_RAW,
    REVISED_C_VALUE,
    _bundle_with_second_bank,
    _head_decision_id,
    _insert_sql_successor,
    _replace_loans_value,
    _successor_of,
    _tick_after,
)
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
from mx_bank_monitor.config.models import MetricDefinition
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.persistence import public_metrics
from mx_bank_monitor.persistence.public_metrics import (
    PublicationReport,
    PublicMetricsError,
    publish_bank_metrics,
)
from mx_bank_monitor.persistence.quality_issues import flag_fact, resolve_issue
from mx_bank_monitor.persistence.regulatory_slice import (
    ingest_regulatory_slice,
    record_human_decision,
)
from mx_bank_monitor.settings import Settings

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

runner = CliRunner()

HISTORICAL_SOURCE_URL = (
    "https://portafolioinfdoctos.cnbv.gob.mx/Documentacion/minfo/"
    "CSV/series_historicas/BM/sh_datos_csv_40.zip"
)
CONTENT_COLUMNS = (
    "metric_code, institution_code, period_end, metric_observation_id, "
    "metric_definition_version, metric_label, methodology_description, institution_label, "
    "reporting_scope_code, reporting_scope_label, metric_value, output_unit_code, "
    "display_format, display_decimal_places, comparability, inputs, calculated_at"
)
EXPECTED_INPUT_KEYS = frozenset(
    {
        "role",
        "concept_code",
        "institution_code",
        "period_end",
        "value",
        "unit_code",
        "comparability",
        "mapping_version",
        "reported_fact_id",
        "accepted_by",
        "accepted_at",
        "registration_code",
        "source_concept_code",
        "source_code",
        "source_url",
        "source_sha256",
        "source_first_observed_at",
        "source_locator",
    }
)


@pytest.fixture
def metric() -> MetricDefinition:
    return _bundle_and_source()[0].metrics.metrics[0]


@pytest.fixture
def store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path)


def _assert_fast_views_match(url: str) -> None:
    """The v2 views return exactly the rows of the v1 views they replace."""
    for view in ("serving.current_publishable_facts{}", "semantic.canonical_observations_{}"):
        old, new = (view.format(""), view.format("_v2"))
        if view.endswith("_{}"):
            old, new = (view.format("v1"), view.format("v2"))
        difference = f"(select * from {old} except all select * from {new})"
        reverse = f"(select * from {new} except all select * from {old})"
        assert _scalar(url, f"select count(*) from ({difference} union all {reverse}) d") == 0


def _publish_public(url: str) -> PublicationReport:
    _assert_fast_views_match(url)
    with psycopg.connect(url) as connection:
        return publish_bank_metrics(connection)


def _seed_published(
    url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> PublicationReport:
    _ingest(url, store)
    _calculate(url, metric)
    return _publish_public(url)


def _public_count(url: str) -> int:
    """Count the public rows, all of which must be current."""
    stale = _scalar(
        url,
        "select count(*) from public.regulatory_bank_metrics_v1 published where not exists ("
        "select 1 from serving.current_metric_observations_v2 current_value "
        "where current_value.metric_observation_id = published.metric_observation_id)",
    )
    assert stale == 0
    count = _scalar(url, "select count(*) from public.regulatory_bank_metrics_v1")
    assert type(count) is int
    return count


def _bbva_june_observation_id(url: str) -> int:
    obs_id = _scalar(
        url,
        "select metric_observation_id from public.regulatory_bank_metrics_v1 "
        "where metric_code = 'loans_to_deposits' "
        "and institution_code = 'bbva_mexico' "
        "and period_end = date '2026-06-30'",
    )
    assert type(obs_id) is int
    return obs_id


def _snapshot_public(url: str, *, include_published_at: bool = True) -> list[tuple[object, ...]]:
    columns = f"{CONTENT_COLUMNS}, published_at" if include_published_at else CONTENT_COLUMNS
    return _rows(
        url,
        f"select {columns} from public.regulatory_bank_metrics_v1 "
        "order by metric_code, institution_code, period_end",
    )


def _wait_for_advisory_lock_wait(
    url: str,
    pid: int,
    worker: threading.Thread,
    worker_errors: list[BaseException],
    *,
    timeout: float = 5.0,
) -> None:
    """Poll pg_locks until ``pid`` is blocked on an advisory lock or fail on timeout."""
    deadline = time.monotonic() + timeout
    with psycopg.connect(url, autocommit=True) as observer:
        while time.monotonic() < deadline:
            if worker_errors:
                raise worker_errors[0]
            waiting = observer.execute(
                "select exists ("
                "select 1 from pg_locks "
                "where pid = %s and locktype = 'advisory' and not granted"
                ")",
                (pid,),
            ).fetchone()
            if waiting is not None and waiting[0] is True:
                return
            if not worker.is_alive():
                break
            time.sleep(0.01)
    if worker_errors:
        raise worker_errors[0]
    pytest.fail(f"backend pid {pid} did not block on advisory lock within {timeout}s")


def test_first_publish_populates_full_row_lineage_and_hides_private_fields(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """First publish stores 12 rows with exact numeric/lineage values and no private fields."""
    report = _seed_published(migrated_database_url, store, metric)
    assert report == PublicationReport(inserted=12, removed=0, unchanged=0)
    assert _public_count(migrated_database_url) == 12

    full_rows = _rows(
        migrated_database_url,
        f"select {CONTENT_COLUMNS}, published_at "
        "from public.regulatory_bank_metrics_v1 "
        "where metric_code = 'loans_to_deposits' "
        "and institution_code = 'bbva_mexico' "
        "and period_end = date '2026-06-30'",
    )
    assert len(full_rows) == 1
    row = full_rows[0]
    (
        metric_code,
        institution_code,
        period_end,
        obs_id,
        def_version,
        metric_label,
        methodology,
        institution_label,
        scope_code,
        scope_label,
        metric_value,
        output_unit_code,
        display_format,
        display_decimal_places,
        comparability,
        inputs,
        calculated_at,
        published_at,
    ) = row

    stored_obs = _rows(
        migrated_database_url,
        "select o.metric_observation_id, o.calculated_at "
        "from metrics.metric_observations as o "
        "join registry.institutions as i using (institution_id) "
        "where i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30'",
    )[0]
    assert metric_code == "loans_to_deposits"
    assert institution_code == "bbva_mexico"
    assert period_end == date(2026, 6, 30)
    assert obs_id == stored_obs[0]
    assert def_version == 1
    assert metric_label == "Loans to deposits"
    assert methodology == (
        "Divide gross loans by traditional deposits for the same entity, "
        "period, scope, currency, and compatible units."
    )
    assert institution_label == "BBVA México"
    assert scope_code == "individual_legal_entity"
    assert scope_label == "Individual legal entity"
    assert type(metric_value) is Decimal
    assert metric_value == BASE_RATIO_VALUE
    assert output_unit_code == "ratio"
    assert display_format == "percent"
    assert display_decimal_places == 2
    assert comparability == "EXACT"
    assert calculated_at == stored_obs[1]
    assert isinstance(calculated_at, datetime)
    assert isinstance(published_at, datetime)
    assert published_at >= calculated_at

    expected_sha256 = sha256((FIXTURE_DIR / "sh_datos_40.fixture.zip").read_bytes()).hexdigest()
    fact_meta_rows = _rows(
        migrated_database_url,
        "select i.input_role, f.reported_fact_id, f.source_locator, d.decided_at "
        "from metrics.metric_observation_inputs as i "
        "join reported.reported_facts as f using (reported_fact_id) "
        "join audit.effective_review_decisions as e using (reported_fact_id) "
        "join audit.review_decisions as d using (review_decision_id) "
        "where i.metric_observation_id = %s "
        "order by i.input_role",
        (obs_id,),
    )
    assert len(fact_meta_rows) == 2
    den_meta, num_meta = fact_meta_rows

    assert isinstance(inputs, list)
    assert len(inputs) == 2
    den_entry, num_entry = inputs
    assert isinstance(den_entry, dict) and isinstance(num_entry, dict)
    assert set(den_entry) == EXPECTED_INPUT_KEYS
    assert set(num_entry) == EXPECTED_INPUT_KEYS

    for entry, meta, role, concept_code, expected_val, src_concept in (
        (
            den_entry,
            den_meta,
            "denominator",
            "traditional_deposits",
            "2227046642402.02",
            "40100085",
        ),
        (
            num_entry,
            num_meta,
            "numerator",
            "gross_loans",
            "2196534521928.73",
            "40100185",
        ),
    ):
        assert entry["role"] == role
        assert entry["concept_code"] == concept_code
        assert entry["institution_code"] == "bbva_mexico"
        assert entry["period_end"] == "2026-06-30"
        assert type(entry["value"]) is str
        assert entry["value"] == expected_val
        assert entry["unit_code"] == "MXN"
        assert entry["comparability"] == "EXACT"
        assert entry["mapping_version"] == next(
            item.definition_version
            for item in _bundle_and_source()[0].mappings.mappings
            if item.canonical_concept_code == concept_code
        )
        assert entry["reported_fact_id"] == meta[1]
        assert entry["accepted_by"] == "SYSTEM_POLICY"
        assert isinstance(entry["accepted_at"], str)
        assert datetime.fromisoformat(entry["accepted_at"]) == meta[3]
        assert entry["registration_code"] == "040012"
        assert entry["source_concept_code"] == src_concept
        assert entry["source_code"] == "cnbv_portfolio"
        assert entry["source_url"] == HISTORICAL_SOURCE_URL
        assert entry["source_sha256"] == expected_sha256
        assert isinstance(entry["source_first_observed_at"], str)
        assert datetime.fromisoformat(entry["source_first_observed_at"]) == OBSERVED_AT
        assert entry["source_locator"] == meta[2]
        assert isinstance(entry["source_locator"], dict)
        assert entry["source_locator"]["member"] == "sh_datos_40.csv"
        assert entry["source_locator"]["row"] == {
            "sector": "40",
            "idconcepto": src_concept,
            "entidad": "040012",
            "periodo": "202606",
            "saldo": "130",
        }

    # Record a human revoke + accept with distinctive private fields and verify non-exposure.
    fact_a = _loans_fact(migrated_database_url)
    head_id = _head_decision_id(migrated_database_url, fact_a)
    secret_actor = "private_reviewer_alpha"
    secret_reason = "Private internal review rationale."
    with psycopg.connect(migrated_database_url) as connection:
        revoke_id = record_human_decision(
            connection,
            reported_fact_id=fact_a,
            decision="REVOKE",
            actor_key=secret_actor,
            reason="Temporary human hold.",
            expected_head_decision_id=head_id,
        )
        record_human_decision(
            connection,
            reported_fact_id=fact_a,
            decision="ACCEPT",
            actor_key=secret_actor,
            reason=secret_reason,
            expected_head_decision_id=revoke_id,
        )
    assert _publish_public(migrated_database_url) == PublicationReport(
        inserted=1, removed=0, unchanged=11
    )
    updated_inputs = _scalar(
        migrated_database_url,
        "select inputs from public.regulatory_bank_metrics_v1 "
        "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
    )
    assert isinstance(updated_inputs, list)
    assert updated_inputs[1]["accepted_by"] == "HUMAN"

    storage_keys = [
        str(item[0])
        for item in _rows(
            migrated_database_url, "select storage_key from evidence.source_artifacts"
        )
    ]
    reasons = [
        str(item[0])
        for item in _rows(
            migrated_database_url, "select distinct reason from audit.review_decisions"
        )
    ]
    human_actors = [
        str(item[0])
        for item in _rows(
            migrated_database_url,
            "select distinct human_actor_key from audit.review_decisions "
            "where human_actor_key is not null",
        )
    ]
    assert storage_keys and reasons and secret_actor in human_actors

    serialized_rows = [
        str(item[0])
        for item in _rows(
            migrated_database_url,
            "select to_jsonb(p)::text from public.regulatory_bank_metrics_v1 as p",
        )
    ]
    assert len(serialized_rows) == 12
    for payload in serialized_rows:
        for forbidden in (*storage_keys, *reasons, *human_actors):
            assert forbidden not in payload
    for (entry_list,) in _rows(
        migrated_database_url, "select inputs from public.regulatory_bank_metrics_v1"
    ):
        assert isinstance(entry_list, list)
        for entry in entry_list:
            assert isinstance(entry, dict)
            assert set(entry) == EXPECTED_INPUT_KEYS


def test_publication_copies_and_compares_every_public_column(
    migrated_database_url: str,
) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        columns = {
            name: [
                str(row[0])
                for row in connection.execute(
                    "select attname from pg_catalog.pg_attribute "
                    "where attrelid = %s::regclass and attnum > 0 and not attisdropped "
                    "order by attname",
                    (name,),
                )
            ]
            for name in (
                "public.regulatory_bank_metrics_v1",
                "serving.publishable_bank_metrics_v2",
            )
        }
    published = sorted(column.strip() for column in public_metrics._COLUMNS.split(","))
    assert published == columns["serving.publishable_bank_metrics_v2"]
    assert sorted([*published, "published_at"]) == columns["public.regulatory_bank_metrics_v1"]


def test_second_publish_is_a_noop_preserving_published_at_and_ids(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Repeating publish without changes inserts 0, removes 0, and keeps published_at."""
    _seed_published(migrated_database_url, store, metric)
    before = _snapshot_public(migrated_database_url, include_published_at=True)

    second = _publish_public(migrated_database_url)
    assert second == PublicationReport(inserted=0, removed=0, unchanged=12)
    assert _snapshot_public(migrated_database_url, include_published_at=True) == before


def test_pending_and_rejected_revisions_never_appear_or_withdraw_published_value(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Pending or rejected revisions leave published rows untouched."""
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
    _calculate(migrated_database_url, metric)
    _publish_public(migrated_database_url)
    before = _snapshot_public(migrated_database_url, include_published_at=True)
    fact_a = _loans_fact(migrated_database_url)

    with psycopg.connect(migrated_database_url) as connection:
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

    assert _snapshot_public(migrated_database_url, include_published_at=True) == before
    assert _calculate(migrated_database_url, metric).status == "no_change"
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 12)
    assert _snapshot_public(migrated_database_url, include_published_at=True) == before

    with psycopg.connect(migrated_database_url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="REJECT",
            actor_key="analyst_one",
            reason="Rejected unverified revision.",
            expected_head_decision_id=None,
        )

    assert _snapshot_public(migrated_database_url, include_published_at=True) == before
    assert _calculate(migrated_database_url, metric).status == "no_change"
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 12)
    assert _snapshot_public(migrated_database_url, include_published_at=True) == before


def test_accept_withdraws_at_once_calculate_publish_updates_and_revoke_restores(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """ACCEPT withdraws one row immediately; REVOKE restores the first value without recalc."""
    bundle, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
    _calculate(migrated_database_url, metric)
    _publish_public(migrated_database_url)

    first_obs_id = _bbva_june_observation_id(migrated_database_url)
    other_rows_query = (
        "select institution_code, period_end, metric_observation_id, metric_value, published_at "
        "from public.regulatory_bank_metrics_v1 "
        "where not (institution_code = 'bbva_mexico' and period_end = date '2026-06-30') "
        "order by institution_code, period_end"
    )
    other_eleven_before = _rows(migrated_database_url, other_rows_query)
    assert len(other_eleven_before) == 11

    fact_a = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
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
        accept_b = record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Verified revised balance.",
            expected_head_decision_id=None,
        )

    assert _public_count(migrated_database_url) == 11
    assert _rows(migrated_database_url, other_rows_query) == other_eleven_before

    calc = _calculate(migrated_database_url, metric)
    assert (calc.created, calc.reused) == (1, 11)
    pub_revised = _publish_public(migrated_database_url)
    assert pub_revised == PublicationReport(inserted=1, removed=0, unchanged=11)
    assert _public_count(migrated_database_url) == 12

    revised_row = _rows(
        migrated_database_url,
        "select metric_observation_id, metric_value from public.regulatory_bank_metrics_v1 "
        "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
    )
    assert len(revised_row) == 1
    second_obs_id, revised_val = revised_row[0]
    assert type(second_obs_id) is int and second_obs_id != first_obs_id
    assert revised_val == REVISED_B_RATIO_VALUE

    with psycopg.connect(migrated_database_url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=fact_b,
            decision="REVOKE",
            actor_key="analyst_two",
            reason="Withdrawing revised balance.",
            expected_head_decision_id=accept_b,
        )

    assert _public_count(migrated_database_url) == 11
    assert _rows(migrated_database_url, other_rows_query) == other_eleven_before

    pub_restored = _publish_public(migrated_database_url)
    assert pub_restored == PublicationReport(inserted=1, removed=0, unchanged=11)
    assert _rows(
        migrated_database_url,
        "select metric_observation_id, metric_value from public.regulatory_bank_metrics_v1 "
        "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
    ) == [(first_obs_id, BASE_RATIO_VALUE)]
    assert _rows(migrated_database_url, other_rows_query) == other_eleven_before


def test_withdrawal_rolls_back_with_decision_transaction(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Rolling back a REVOKE transaction leaves the published row untouched."""
    _seed_published(migrated_database_url, store, metric)
    before = _snapshot_public(migrated_database_url, include_published_at=True)
    fact_a = _loans_fact(migrated_database_url)
    head_id = _head_decision_id(migrated_database_url, fact_a)

    class _AbortTransaction(RuntimeError):
        pass

    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(_AbortTransaction),
        connection.transaction(),
    ):
        connection.execute("set transaction isolation level read committed")
        connection.execute("set local role service_role")
        connection.execute(
            "insert into audit.review_decisions ("
            "reported_fact_id, decision, decided_at, actor_kind, human_actor_key, "
            "reason, corrects_review_decision_id"
            ") values ("
            "%s, 'REVOKE', clock_timestamp(), 'HUMAN', 'analyst_one', "
            "'Simulated rollback.', %s"
            ")",
            (fact_a, head_id),
        )
        inside = connection.execute(
            "select count(*) from public.regulatory_bank_metrics_v1"
        ).fetchone()
        assert inside == (11,)
        assert _public_count(migrated_database_url) == 12
        raise _AbortTransaction

    assert _snapshot_public(migrated_database_url, include_published_at=True) == before


def test_flag_fact_withdraws_public_row_at_once(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """flag_fact on an accepted input immediately withdraws its published metric row."""
    _seed_published(migrated_database_url, store, metric)
    fact_a = _loans_fact(migrated_database_url)

    with psycopg.connect(migrated_database_url) as connection:
        flag_fact(
            connection,
            reported_fact_id=fact_a,
            severity="BLOCKER",
            code="suspected_error",
            actor_key="analyst_one",
            reason="Flagging accepted loan balance.",
        )

    assert _public_count(migrated_database_url) == 11
    assert (
        _rows(
            migrated_database_url,
            "select 1 from public.regulatory_bank_metrics_v1 "
            "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
        )
        == []
    )
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 11)


@pytest.mark.parametrize("severity", ["BLOCKER", "REVIEW"])
def test_metric_observation_issue_severity_controls_publication(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    severity: str,
) -> None:
    """BLOCKER/REVIEW on an observation withdraws it until resolved; WARNING does not."""
    _seed_published(migrated_database_url, store, metric)
    obs_id = _bbva_june_observation_id(migrated_database_url)

    with psycopg.connect(migrated_database_url) as connection:
        with connection.transaction():
            connection.execute("set local role service_role")
            connection.execute(
                "insert into audit.quality_issues ("
                "issue_code, severity, details, metric_observation_id"
                ") values ('informational_note', 'WARNING', '{}'::jsonb, %s)",
                (obs_id,),
            )

        assert _public_count(migrated_database_url) == 12
        assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 12)

        with connection.transaction():
            connection.execute("set local role service_role")
            row = connection.execute(
                "insert into audit.quality_issues ("
                "issue_code, severity, details, metric_observation_id"
                ") values ('metric_anomaly', %s, '{}'::jsonb, %s) "
                "returning quality_issue_id",
                (severity, obs_id),
            ).fetchone()
        assert row is not None and type(row[0]) is int
        issue_id = row[0]

        assert _public_count(migrated_database_url) == 11
        assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 11)
        assert _public_count(migrated_database_url) == 11

        resolve_issue(
            connection,
            quality_issue_id=issue_id,
            actor_key="analyst_two",
            reason="Verified metric observation.",
        )

    assert _publish_public(migrated_database_url) == PublicationReport(1, 0, 11)
    assert _bbva_june_observation_id(migrated_database_url) == obs_id


def test_competing_accepted_siblings_withdraw_and_keep_row_out(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Accepting a competing sibling immediately withdraws the row and keeps it unpublished."""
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
        _calculate(migrated_database_url, metric)
        assert _publish_public(migrated_database_url) == PublicationReport(12, 0, 0)

        record_human_decision(
            connection,
            reported_fact_id=sibling_2,
            decision="ACCEPT",
            actor_key="analyst_two",
            reason="Accepted competing extraction branch.",
            expected_head_decision_id=None,
        )

    assert _public_count(migrated_database_url) == 11
    assert (
        _rows(
            migrated_database_url,
            "select 1 from public.regulatory_bank_metrics_v1 "
            "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
        )
        == []
    )
    assert _calculate(migrated_database_url, metric).created == 0
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 11)
    assert _public_count(migrated_database_url) == 11


def test_identity_correction_accept_withdraws_old_institution_row(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Accepting an IDENTITY_CORRECTION to another registration withdraws the old bank's row."""
    _, source = _bundle_and_source()
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _bundle_with_second_bank())
        ingest_regulatory_slice(
            connection, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        _calculate(migrated_database_url, metric)
        assert _publish_public(migrated_database_url) == PublicationReport(12, 0, 0)

        fact_a = _loans_fact(migrated_database_url)
        new_reg_id = _scalar(
            migrated_database_url,
            "select regulatory_registration_id from registry.regulatory_registrations "
            "where registration_code = '040021'",
        )
        assert isinstance(new_reg_id, UUID)

        fact_ic = _insert_sql_successor(
            connection,
            predecessor_id=fact_a,
            supersession_reason="IDENTITY_CORRECTION",
            registration_id=new_reg_id,
            identity_definition_hash="b" * 64,
        )
        assert _public_count(migrated_database_url) == 12

        record_human_decision(
            connection,
            reported_fact_id=fact_ic,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Confirmed registration reassignment.",
            expected_head_decision_id=None,
        )

    assert _public_count(migrated_database_url) == 11
    assert (
        _rows(
            migrated_database_url,
            "select 1 from public.regulatory_bank_metrics_v1 "
            "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
        )
        == []
    )
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 11)


@pytest.mark.parametrize("lifecycle", ["active", "retired"])
def test_new_or_retired_metric_definition_removes_old_rows_on_next_publish(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    lifecycle: str,
) -> None:
    """A newer active or retired metric definition removes superseded v1 rows on publish."""
    _seed_published(migrated_database_url, store, metric)

    def bump_metric(documents: dict[str, Any]) -> None:
        item = documents["metrics"]["metrics"][0]
        item["definition_version"] = 2
        item["lifecycle"] = lifecycle
        item["label"] = f"Loans to deposits v2 ({lifecycle})"

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _edited_bundle(bump_metric))

    assert _publish_public(migrated_database_url) == PublicationReport(
        inserted=0, removed=12, unchanged=0
    )
    assert _public_count(migrated_database_url) == 0


def test_new_institution_label_replaces_only_that_institution_rows(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """A new institution definition label replaces only that institution's published rows."""
    _seed_published(migrated_database_url, store, metric)
    query = (
        "select institution_code, period_end, metric_observation_id, "
        "institution_label, published_at "
        "from public.regulatory_bank_metrics_v1 "
        "order by institution_code, period_end"
    )
    before = _rows(migrated_database_url, query)
    banorte_before = [row for row in before if row[0] == "banorte"]
    other_before = [row for row in before if row[0] != "banorte"]
    assert len(banorte_before) == 3 and len(other_before) == 9
    max_before = max(row[4] for row in before if isinstance(row[4], datetime))

    def rename_banorte(documents: dict[str, Any]) -> None:
        banorte = _item(documents["institutions"]["institutions"], "banorte")
        banorte["definition_version"] = 2
        banorte["canonical_label"] = "Banorte Renombrado"

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _edited_bundle(rename_banorte))

    _tick_after(migrated_database_url, max_before)
    report = _publish_public(migrated_database_url)
    assert report == PublicationReport(inserted=3, removed=3, unchanged=9)

    after = _rows(migrated_database_url, query)
    banorte_after = [row for row in after if row[0] == "banorte"]
    other_after = [row for row in after if row[0] != "banorte"]
    assert other_after == other_before
    assert len(banorte_after) == 3
    for old_row, new_row in zip(banorte_before, banorte_after, strict=True):
        assert new_row[:3] == old_row[:3]
        assert new_row[3] == "Banorte Renombrado"
        assert isinstance(old_row[4], datetime) and isinstance(new_row[4], datetime)
        assert new_row[4] > old_row[4]


def test_publish_is_atomic_on_insert_failure_and_refuses_open_transaction(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """An insert failure rolls back the delete and leaves prior rows; open tx is refused."""
    _seed_published(migrated_database_url, store, metric)
    before = _snapshot_public(migrated_database_url, include_published_at=True)

    def rename_banorte(documents: dict[str, Any]) -> None:
        banorte = _item(documents["institutions"]["institutions"], "banorte")
        banorte["definition_version"] = 2
        banorte["canonical_label"] = "Banorte Nuevo"

    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, _edited_bundle(rename_banorte))

    with psycopg.connect(migrated_database_url, autocommit=True) as admin:
        admin.execute(
            "create function public.test_fail_public_insert() returns trigger "
            "language plpgsql as $$ begin "
            "raise exception 'simulated public insert failure'; "
            "end; $$"
        )
        admin.execute(
            "create trigger test_fail_public_insert "
            "before insert on public.regulatory_bank_metrics_v1 "
            "for each row execute function public.test_fail_public_insert()"
        )

    try:
        with pytest.raises(PublicMetricsError, match="SQLSTATE P0001"):
            _publish_public(migrated_database_url)
        assert _snapshot_public(migrated_database_url, include_published_at=True) == before
    finally:
        with psycopg.connect(migrated_database_url, autocommit=True) as admin:
            admin.execute(
                "drop trigger if exists test_fail_public_insert "
                "on public.regulatory_bank_metrics_v1"
            )
            admin.execute("drop function if exists public.test_fail_public_insert()")

    with psycopg.connect(migrated_database_url) as connection:
        connection.execute("select 1")
        with pytest.raises(PublicMetricsError, match="without an open transaction"):
            publish_bank_metrics(connection)


def test_publish_waits_for_uncommitted_revoke_and_skips_revoked_value(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Publishing waits for an uncommitted REVOKE and never publishes the revoked value."""
    _ingest(migrated_database_url, store)
    _calculate(migrated_database_url, metric)
    fact_a = _loans_fact(migrated_database_url)
    head_id = _head_decision_id(migrated_database_url, fact_a)

    worker_pid: list[int] = []
    worker_report: list[PublicationReport] = []
    worker_errors: list[BaseException] = []
    pid_ready = threading.Event()

    def run_publish() -> None:
        try:
            with psycopg.connect(
                migrated_database_url, options="-c lock_timeout=5000"
            ) as pub_conn:
                worker_pid.append(pub_conn.info.backend_pid)
                pid_ready.set()
                worker_report.append(publish_bank_metrics(pub_conn))
        except BaseException as exc:
            worker_errors.append(exc)
            pid_ready.set()

    worker = threading.Thread(target=run_publish, daemon=True)
    with psycopg.connect(migrated_database_url) as revoker:
        try:
            with revoker.transaction():
                revoker.execute("set transaction isolation level read committed")
                revoker.execute("set local role service_role")
                revoker.execute(
                    "insert into audit.review_decisions ("
                    "reported_fact_id, decision, decided_at, actor_kind, human_actor_key, "
                    "reason, corrects_review_decision_id"
                    ") values ("
                    "%s, 'REVOKE', clock_timestamp(), 'HUMAN', 'analyst_one', "
                    "'Uncommitted concurrent revoke.', %s"
                    ")",
                    (fact_a, head_id),
                )
                worker.start()
                assert pid_ready.wait(timeout=5.0)
                if worker_errors:
                    raise worker_errors[0]
                _wait_for_advisory_lock_wait(
                    migrated_database_url, worker_pid[0], worker, worker_errors
                )
                assert worker.is_alive()
        finally:
            worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert worker_errors == []
    assert worker_report == [PublicationReport(inserted=11, removed=0, unchanged=0)]
    assert _public_count(migrated_database_url) == 11
    assert (
        _rows(
            migrated_database_url,
            "select 1 from public.regulatory_bank_metrics_v1 "
            "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
        )
        == []
    )


def test_revoke_waits_for_uncommitted_publish_and_then_withdraws_row(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """A REVOKE waits for an uncommitted publication and then immediately withdraws the row."""
    _ingest(migrated_database_url, store)
    _calculate(migrated_database_url, metric)
    fact_a = _loans_fact(migrated_database_url)
    head_id = _head_decision_id(migrated_database_url, fact_a)

    worker_pid: list[int] = []
    worker_errors: list[BaseException] = []
    pid_ready = threading.Event()

    def run_revoke() -> None:
        try:
            with psycopg.connect(
                migrated_database_url, options="-c lock_timeout=5000"
            ) as rev_conn:
                worker_pid.append(rev_conn.info.backend_pid)
                pid_ready.set()
                record_human_decision(
                    rev_conn,
                    reported_fact_id=fact_a,
                    decision="REVOKE",
                    actor_key="analyst_one",
                    reason="Concurrent revoke during publish.",
                    expected_head_decision_id=head_id,
                )
        except BaseException as exc:
            worker_errors.append(exc)
            pid_ready.set()

    worker = threading.Thread(target=run_revoke, daemon=True)
    with psycopg.connect(migrated_database_url) as publisher:
        try:
            with publisher.transaction():
                publisher.execute("set transaction isolation level read committed")
                publisher.execute("set local role service_role")
                publisher.execute(
                    "select pg_advisory_xact_lock_shared(hashtextextended('mbm.definitions', 0)), "
                    "pg_advisory_xact_lock(hashtextextended('mbm.public_metrics', 0))"
                )
                inserted = publisher.execute(
                    (
                        f"insert into public.regulatory_bank_metrics_v1 ({CONTENT_COLUMNS}) "
                        f"select {CONTENT_COLUMNS} from serving.publishable_bank_metrics_v2"
                    ).encode()
                ).rowcount
                assert inserted == 12

                worker.start()
                assert pid_ready.wait(timeout=5.0)
                if worker_errors:
                    raise worker_errors[0]
                _wait_for_advisory_lock_wait(
                    migrated_database_url, worker_pid[0], worker, worker_errors
                )
                assert worker.is_alive()
        finally:
            worker.join(timeout=5.0)

    assert not worker.is_alive()
    assert worker_errors == []
    assert _public_count(migrated_database_url) == 11
    assert (
        _rows(
            migrated_database_url,
            "select 1 from public.regulatory_bank_metrics_v1 "
            "where institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
        )
        == []
    )


def test_revoke_and_observation_blocker_refused_in_repeatable_read(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """REVOKE and observation BLOCKER are both refused inside REPEATABLE READ transactions."""
    _seed_published(migrated_database_url, store, metric)
    fact_a = _loans_fact(migrated_database_url)
    obs_id = _bbva_june_observation_id(migrated_database_url)
    match = "withdrawing public metrics requires a read committed transaction"

    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(errors.RaiseException, match=match),
        connection.transaction(),
    ):
        connection.execute("set transaction isolation level repeatable read")
        connection.execute("set local role service_role")
        connection.execute(
            "insert into audit.review_decisions ("
            "reported_fact_id, decision, decided_at, actor_kind, human_actor_key, reason"
            ") values ("
            "%s, 'REVOKE', clock_timestamp(), 'HUMAN', 'analyst_one', 'Too isolated.'"
            ")",
            (fact_a,),
        )

    with (
        psycopg.connect(migrated_database_url) as connection,
        pytest.raises(errors.RaiseException, match=match),
        connection.transaction(),
    ):
        connection.execute("set transaction isolation level repeatable read")
        connection.execute("set local role service_role")
        connection.execute(
            "insert into audit.quality_issues ("
            "issue_code, severity, details, metric_observation_id"
            ") values ('metric_anomaly', 'BLOCKER', '{}'::jsonb, %s)",
            (obs_id,),
        )

    assert _public_count(migrated_database_url) == 12


def test_public_table_access_rls_policy_and_legacy_table_intact(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Access grants, RLS policy, and legacy public.bank_metrics match the PR26 contract."""
    _seed_published(migrated_database_url, store, metric)

    with psycopg.connect(migrated_database_url) as connection:
        for role in ("anon", "authenticated"):
            with connection.transaction():
                connection.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
                count_row = connection.execute(
                    "select count(*) from public.regulatory_bank_metrics_v1"
                ).fetchone()
                assert count_row == (12,)

            for statement in (
                "insert into public.regulatory_bank_metrics_v1 (metric_code) values ('x')",
                "update public.regulatory_bank_metrics_v1 set metric_label = 'x'",
                "delete from public.regulatory_bank_metrics_v1",
                "truncate public.regulatory_bank_metrics_v1",
                "select 1 from serving.current_metric_observations",
                "select 1 from serving.current_metric_observations_v2",
                "select 1 from serving.publishable_bank_metrics_v1",
                "select 1 from serving.publishable_bank_metrics_v2",
                "select serving.lock_public_metrics_for_withdrawal()",
            ):
                with (
                    pytest.raises(errors.InsufficientPrivilege),
                    connection.transaction(),
                ):
                    connection.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
                    connection.execute(statement.encode("utf-8"))

            for func_sig in (
                "serving.lock_public_metrics_for_withdrawal()",
                "serving.withdraw_metrics_after_review_decision()",
                "serving.withdraw_metric_after_quality_issue()",
            ):
                assert not _scalar(
                    migrated_database_url,
                    "select has_function_privilege(%s, %s, 'EXECUTE')",
                    (role, func_sig),
                )

            assert (
                _scalar(
                    migrated_database_url,
                    "select count(*) from pg_class as c "
                    "join pg_namespace as n on n.oid = c.relnamespace "
                    "where n.nspname in ("
                    "'evidence', 'registry', 'reported', 'semantic', 'metrics', 'audit', 'serving'"
                    ") and c.relkind in ('r', 'p', 'v', 'm', 'f') "
                    "and has_table_privilege(%s, format('%%I.%%I', n.nspname, c.relname), "
                    "'SELECT, INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER')",
                    (role,),
                )
                == 0
            )

        assert not _scalar(
            migrated_database_url,
            "select has_table_privilege("
            "'service_role', 'public.regulatory_bank_metrics_v1', 'UPDATE'"
            ")",
        )
        with pytest.raises(errors.InsufficientPrivilege), connection.transaction():
            connection.execute("set local role service_role")
            connection.execute(
                "update public.regulatory_bank_metrics_v1 set metric_label = 'mutated'"
            )

    assert (
        _scalar(
            migrated_database_url,
            "select relrowsecurity from pg_class "
            "where oid = 'public.regulatory_bank_metrics_v1'::regclass",
        )
        is True
    )
    policies = _rows(
        migrated_database_url,
        "select policyname, cmd, roles::text[], qual from pg_policies "
        "where schemaname = 'public' and tablename = 'regulatory_bank_metrics_v1'",
    )
    assert policies == [
        ("regulatory_bank_metrics_v1_public_read", "SELECT", ["anon", "authenticated"], "true")
    ]

    assert _scalar(migrated_database_url, "select count(*) from public.bank_metrics") == 0
    assert (
        _scalar(
            migrated_database_url,
            "select relrowsecurity from pg_class where oid = 'public.bank_metrics'::regclass",
        )
        is True
    )
    assert _rows(
        migrated_database_url,
        "select policyname, cmd, roles::text[], qual from pg_policies "
        "where schemaname = 'public' and tablename = 'bank_metrics'",
    ) == [("Public metrics are readable", "SELECT", ["anon", "authenticated"], "true")]


def test_rebuild_after_service_role_delete_restores_same_content(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
) -> None:
    """Deleting all public rows as service_role and republishing rebuilds identical content."""
    _seed_published(migrated_database_url, store, metric)
    content_before = _snapshot_public(migrated_database_url, include_published_at=False)
    published_before = [
        row[0]
        for row in _rows(
            migrated_database_url, "select published_at from public.regulatory_bank_metrics_v1"
        )
    ]
    max_before = max(ts for ts in published_before if isinstance(ts, datetime))

    _tick_after(migrated_database_url, max_before)
    with psycopg.connect(migrated_database_url) as connection, connection.transaction():
        connection.execute("set local role service_role")
        connection.execute("delete from public.regulatory_bank_metrics_v1")
    assert _public_count(migrated_database_url) == 0

    rebuilt = _publish_public(migrated_database_url)
    assert rebuilt == PublicationReport(inserted=12, removed=0, unchanged=0)
    assert _snapshot_public(migrated_database_url, include_published_at=False) == content_before

    published_after = [
        row[0]
        for row in _rows(
            migrated_database_url, "select published_at from public.regulatory_bank_metrics_v1"
        )
    ]
    assert len(published_after) == 12
    assert all(isinstance(ts, datetime) and ts > max_before for ts in published_after)


def test_cli_publish_metrics_prints_counts(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """publish-metrics prints inserted, removed, and unchanged counts."""
    _ingest(migrated_database_url, store)
    _calculate(migrated_database_url, metric)
    settings = Settings(_env_file=None, database_url=migrated_database_url)
    monkeypatch.setattr(cli, "get_settings", lambda: settings)

    first = runner.invoke(cli.app, ["publish-metrics"])
    assert first.exit_code == 0
    assert first.output.strip() == "public metrics published: inserted=12 removed=0 unchanged=0"

    second = runner.invoke(cli.app, ["publish-metrics"])
    assert second.exit_code == 0
    assert second.output.strip() == "public metrics published: inserted=0 removed=0 unchanged=12"


def test_cli_publish_metrics_rejects_missing_database(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """publish-metrics fails cleanly when MBM_DATABASE_URL is not configured."""
    monkeypatch.setattr(cli, "get_settings", lambda: Settings(_env_file=None))
    result = runner.invoke(cli.app, ["publish-metrics"])
    assert result.exit_code != 0
    assert "MBM_DATABASE_URL is not configured" in result.output


def test_reject_after_accept_withdraws_public_row(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    """A direct REJECT of an accepted fact withdraws its value like a REVOKE does."""
    _seed_published(migrated_database_url, store, metric)
    fact_a = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=fact_a,
            decision="REJECT",
            actor_key="analyst_one",
            reason="The accepted value was wrong.",
            expected_head_decision_id=_head_decision_id(migrated_database_url, fact_a),
        )
    assert _public_count(migrated_database_url) == 11


def test_deciding_on_a_displaced_version_keeps_the_published_revision(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    """Revoking or accepting again the older version does not touch the newer published one."""
    _, source = _bundle_and_source()
    _seed_published(migrated_database_url, store, metric)
    fact_a = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        revised = _build_outcome(
            source,
            historical_csv=_replace_loans_value(REVISED_B_RAW),
            observed_at=OBSERVED_AT + timedelta(days=1),
        )
        ingest_regulatory_slice(connection, revised, store, source=source, git_sha=GIT_SHA)
        fact_b = _successor_of(migrated_database_url, fact_a)
        head: int | None = None
        for fact_id, decision in ((fact_b, "ACCEPT"), (fact_a, "REVOKE"), (fact_a, "ACCEPT")):
            if fact_id == fact_a:
                head = _head_decision_id(migrated_database_url, fact_a)
            record_human_decision(
                connection,
                reported_fact_id=fact_id,
                decision=decision,
                actor_key="analyst_one",
                reason="Reviewed.",
                expected_head_decision_id=head,
            )
            if fact_id == fact_b:
                assert _public_count(migrated_database_url) == 11
                _calculate(migrated_database_url, metric)
                assert _publish_public(migrated_database_url).inserted == 1
            assert _public_count(migrated_database_url) == 12


def test_accepting_another_chain_for_the_same_value_withdraws_the_ambiguous_row(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    """Two accepted chains for one canonical value make it ambiguous, so it leaves the table."""
    _seed_published(migrated_database_url, store, metric)
    fact_a = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        successor = _insert_sql_successor(
            connection,
            predecessor_id=fact_a,
            supersession_reason="EXTRACTION_CORRECTION",
            parser_version="2",
            raw_value=REVISED_C_RAW,
            parsed_value=REVISED_C_VALUE,
        )
        # No supported writer creates a second chain, so the link is removed behind the triggers.
        connection.execute("set local session_replication_role = replica")
        connection.execute(
            "update reported.reported_facts set predecessor_reported_fact_id = null, "
            "supersession_reason = null where reported_fact_id = %s",
            (successor,),
        )
        connection.commit()
        record_human_decision(
            connection,
            reported_fact_id=successor,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Accepted a second chain.",
            expected_head_decision_id=None,
        )
    assert _public_count(migrated_database_url) == 11
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 11)


@pytest.mark.parametrize("published_version", ["predecessor", "sibling"])
def test_accepting_a_revision_of_another_month_withdraws_the_displaced_value(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    published_version: str,
) -> None:
    """A correction may move a fact to another month; the value it leaves is withdrawn too."""
    _seed_published(migrated_database_url, store, metric)
    fact_a = _loans_fact(migrated_database_url)
    with psycopg.connect(migrated_database_url) as connection:
        if published_version == "sibling":
            sibling = _insert_sql_successor(
                connection,
                predecessor_id=fact_a,
                supersession_reason="EXTRACTION_CORRECTION",
                parser_version="3",
            )
            record_human_decision(
                connection,
                reported_fact_id=sibling,
                decision="ACCEPT",
                actor_key="analyst_one",
                reason="First correction.",
                expected_head_decision_id=None,
            )
            _calculate(migrated_database_url, metric)
            assert _publish_public(migrated_database_url).inserted == 1
        successor = _insert_sql_successor(
            connection,
            predecessor_id=fact_a,
            supersession_reason="EXTRACTION_CORRECTION",
            parser_version="2",
        )
        # The helper copies the month, so the test moves the pending fact behind the triggers.
        connection.execute("set local session_replication_role = replica")
        connection.execute(
            "update reported.reported_facts set period_end = date '2026-07-31' "
            "where reported_fact_id = %s",
            (successor,),
        )
        connection.commit()
        record_human_decision(
            connection,
            reported_fact_id=successor,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="The value belongs to July.",
            expected_head_decision_id=None,
        )
    assert _public_count(migrated_database_url) == 11


@pytest.mark.parametrize(
    ("table", "key", "code_table", "code_column", "code", "remaining"),
    [
        (
            "registry.institution_definition_versions",
            "institution_id",
            "registry.institutions",
            "institution_code",
            "banorte",
            9,
        ),
        (
            "registry.reporting_scope_versions",
            "reporting_scope_id",
            "registry.reporting_scopes",
            "scope_code",
            "individual_legal_entity",
            0,
        ),
    ],
)
def test_definition_that_is_not_active_leaves_the_public_table(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    table: str,
    key: str,
    code_table: str,
    code_column: str,
    code: str,
    remaining: int,
) -> None:
    """The next publish removes values whose institution or scope is no longer active."""
    _seed_published(migrated_database_url, store, metric)
    with psycopg.connect(migrated_database_url, autocommit=True) as connection:
        schema, name = table.split(".")
        columns = [
            str(row[0])
            for row in connection.execute(
                "select column_name from information_schema.columns "
                "where table_schema = %s and table_name = %s and column_name <> all(%s)",
                (schema, name, ["definition_version", "lifecycle", name[:-1] + "_id"]),
            ).fetchall()
        ]
        copied = ", ".join(columns)
        connection.execute(
            f"insert into {table} (definition_version, lifecycle, {copied}) "
            f"select definition_version + 1, 'review_required', {copied} from {table} "
            f"where {key} = (select {key} from {code_table} where {code_column} = %s)",
            (code,),
        )
    report = _publish_public(migrated_database_url)
    assert report == PublicationReport(0, 12 - remaining, remaining)


def _seed_all_metrics(
    url: str,
    store: LocalArtifactStore,
    *,
    overrides: dict[tuple[str, str, str, str], str] | None = None,
) -> None:
    _backfill_two_months(url, store, overrides=overrides)
    for code in ("loans_to_deposits", "loans_market_share", "deposits_market_share"):
        _calculate(url, _metric_by_code(code))
    assert _publish_public(url) == PublicationReport(inserted=24, removed=0, unchanged=0)


def test_market_share_public_row_exposes_total_institution_and_period_in_lineage(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    overrides = {
        ("202606", "040012", "40100185", "130"): "2500000000.0",
        ("202606", "5", "40100185", "130"): "10000000000.0",
    }
    _seed_all_metrics(migrated_database_url, store, overrides=overrides)
    total_loans_fact = _total_fact_id(migrated_database_url, "gross_loans", "2026-06-30")

    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from public.regulatory_bank_metrics_v1 "
            "where institution_code = 'banca_multiple_total'",
        )
        == 0
    )

    row = _rows(
        migrated_database_url,
        "select metric_value, inputs from public.regulatory_bank_metrics_v1 "
        "where metric_code = 'loans_market_share' "
        "and institution_code = 'bbva_mexico' and period_end = date '2026-06-30'",
    )
    assert len(row) == 1
    metric_value, inputs = row[0]
    assert metric_value == Decimal("0.250000000000000000")
    assert isinstance(inputs, list) and len(inputs) == 2
    den_entry, num_entry = inputs
    assert set(den_entry) == EXPECTED_INPUT_KEYS
    assert set(num_entry) == EXPECTED_INPUT_KEYS
    assert den_entry["role"] == "denominator"
    assert den_entry["institution_code"] == "banca_multiple_total"
    assert den_entry["registration_code"] == "5"
    assert den_entry["period_end"] == "2026-06-30"
    assert den_entry["reported_fact_id"] == total_loans_fact
    assert den_entry["value"] == "10000000000.0"
    assert num_entry["role"] == "numerator"
    assert num_entry["institution_code"] == "bbva_mexico"
    assert num_entry["period_end"] == "2026-06-30"
    assert num_entry["value"] == "2500000000.0"


def _accept_second_chain(url: str, predecessor_id: int) -> None:
    """Accept another chain for the same month and concept, which makes the input ambiguous."""
    with psycopg.connect(url) as connection:
        second_chain = _insert_sql_successor(
            connection,
            predecessor_id=predecessor_id,
            supersession_reason="EXTRACTION_CORRECTION",
            parser_version="2",
            raw_value="9999999999.00000",
            parsed_value=Decimal("9999999999.00000"),
        )
        connection.execute("set local session_replication_role = replica")
        connection.execute(
            "update reported.reported_facts set predecessor_reported_fact_id = null, "
            "supersession_reason = null where reported_fact_id = %s",
            (second_chain,),
        )
        connection.commit()
        record_human_decision(
            connection,
            reported_fact_id=second_chain,
            decision="ACCEPT",
            actor_key="analyst_one",
            reason="Accepted second chain.",
            expected_head_decision_id=None,
        )


def test_two_accepted_chains_for_total_withdraw_only_that_months_market_shares(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    _seed_all_metrics(migrated_database_url, store)
    total_june = _total_fact_id(migrated_database_url, "gross_loans", "2026-06-30")

    _accept_second_chain(migrated_database_url, total_june)

    assert _public_count(migrated_database_url) == 20
    remaining = _rows(
        migrated_database_url,
        "select metric_code, period_end, count(*) from public.regulatory_bank_metrics_v1 "
        "group by 1, 2 order by 1, 2",
    )
    assert remaining == [
        ("deposits_market_share", date(2026, 5, 31), 4),
        ("deposits_market_share", date(2026, 6, 30), 4),
        ("loans_market_share", date(2026, 5, 31), 4),
        ("loans_to_deposits", date(2026, 5, 31), 4),
        ("loans_to_deposits", date(2026, 6, 30), 4),
    ]
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 20)


def test_revoking_total_fact_withdraws_market_shares_but_not_loans_to_deposits(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    _seed_all_metrics(migrated_database_url, store)
    total_june = _total_fact_id(migrated_database_url, "gross_loans", "2026-06-30")
    head_id = _head_decision_id(migrated_database_url, total_june)

    with psycopg.connect(migrated_database_url) as connection:
        record_human_decision(
            connection,
            reported_fact_id=total_june,
            decision="REVOKE",
            actor_key="analyst_one",
            reason="System total balance under review.",
            expected_head_decision_id=head_id,
        )

    assert _public_count(migrated_database_url) == 20
    remaining = _rows(
        migrated_database_url,
        "select metric_code, period_end, count(*) from public.regulatory_bank_metrics_v1 "
        "group by 1, 2 order by 1, 2",
    )
    assert remaining == [
        ("deposits_market_share", date(2026, 5, 31), 4),
        ("deposits_market_share", date(2026, 6, 30), 4),
        ("loans_market_share", date(2026, 5, 31), 4),
        ("loans_to_deposits", date(2026, 5, 31), 4),
        ("loans_to_deposits", date(2026, 6, 30), 4),
    ]
    assert _publish_public(migrated_database_url) == PublicationReport(0, 0, 20)


@pytest.mark.parametrize("change", ["ambiguous", "revoked"])
def test_a_changed_base_month_withdraws_the_growth_of_the_later_leap_year_months(
    migrated_database_url: str, store: LocalArtifactStore, change: str
) -> None:
    _backfill_periods(
        migrated_database_url, store, ("202302", "202402", "202502"), later_period="202503"
    )
    _calculate(migrated_database_url, _metric_by_code("loans_yoy_growth"))
    assert _publish_public(migrated_database_url) == PublicationReport(8, 0, 0)
    fact_id = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "gross_loans", "2024-02-29"
    )

    if change == "ambiguous":
        _accept_second_chain(migrated_database_url, fact_id)
    else:
        with psycopg.connect(migrated_database_url) as connection:
            record_human_decision(
                connection,
                reported_fact_id=fact_id,
                decision="REVOKE",
                actor_key="analyst_one",
                reason="Balance under review.",
                expected_head_decision_id=_head_decision_id(migrated_database_url, fact_id),
            )

    # The fact is the current value of February 2024 and the base of February 2025.
    assert _rows(
        migrated_database_url,
        "select institution_code, period_end from public.regulatory_bank_metrics_v1 "
        "where institution_code = 'bbva_mexico'",
    ) == []
    assert _public_count(migrated_database_url) == 6


def test_publish_refreshes_the_statistics_of_every_v1_table(migrated_database_url: str) -> None:
    unknown = (
        "select count(*) from pg_class c join pg_namespace n on n.oid = c.relnamespace "
        "where c.relkind = 'r' and c.reltuples < 0 and n.nspname in "
        "('audit', 'evidence', 'metrics', 'registry', 'reported', 'semantic')"
    )
    with psycopg.connect(migrated_database_url, autocommit=True) as connection:
        before = connection.execute(unknown).fetchone()
        publish_bank_metrics(connection)
        after = connection.execute(unknown).fetchone()
    assert before is not None and before[0] > 0
    assert after == (0,)
