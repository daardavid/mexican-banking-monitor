"""Exact arithmetic and audited runs of the first versioned metric."""

from __future__ import annotations

import inspect
from contextlib import nullcontext
from copy import deepcopy
from datetime import date
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from test_backfill import _synthetic_concept_catalog_csv, _synthetic_historical_csv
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
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.config.models import ConfigBundle, MetricDefinition
from mx_bank_monitor.domain import metric_engine
from mx_bank_monitor.domain.metric_engine import (
    METRIC_IMPLEMENTATIONS,
    MetricImplementation,
    MetricUndefinedError,
    round_half_even,
)
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.ingestion.cnbv_period_window import period_window
from mx_bank_monitor.persistence import metric_runs
from mx_bank_monitor.persistence.backfill import run_backfill
from mx_bank_monitor.persistence.metric_runs import MetricRunError, SkippedMetric, calculate_metric
from mx_bank_monitor.persistence.postgres import PostgresRepository
from mx_bank_monitor.persistence.quality_issues import list_open_issues
from mx_bank_monitor.persistence.regulatory_slice import (
    ingest_regulatory_slice,
    record_human_decision,
)
from mx_bank_monitor.settings import Settings

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

_MARKET_SHARE_HASH = "766daaa0b9b20426d4aa6d5094dfd6a37fd0955bcb1810a7e54b48259271f259"
_RETURN_HASH = "1363bf60c789f94e8296cf941e45b0e465d7e7538a4e6a02362e227e21b0afd0"
_GROWTH_HASH = "36524e337fe342e3068d299bede86ad165dfe4a171ace5bebd0d64a142b1db7a"

# A changed implementation must come with a new metric definition version. Update both together.
REVIEWED_IMPLEMENTATIONS = {
    ("loans_to_deposits", 1): "46110b325f4d4c529309278e083d45f4bcee2b3139a60e7b0363862891a3e0c8",
    ("loans_market_share", 1): _MARKET_SHARE_HASH,
    ("deposits_market_share", 1): _MARKET_SHARE_HASH,
    ("loans_yoy_growth", 1): _GROWTH_HASH,
    ("deposits_yoy_growth", 1): _GROWTH_HASH,
    ("delinquency_ratio", 1): "ba3b6366aa7dd9fa6c0b1a283904d1491bb6426ca9e76596db10c391896bea4f",
    ("return_on_assets", 1): _RETURN_HASH,
    ("return_on_equity", 1): _RETURN_HASH,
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
        METRIC_IMPLEMENTATIONS["loans_to_deposits"].calculate(
            {"numerator": Decimal(1), "denominator": Decimal(denominator)}
        )


@pytest.mark.parametrize("denominator", ["0", "-1"])
def test_market_share_needs_positive_total(denominator: str) -> None:
    with pytest.raises(MetricUndefinedError, match="denominator_not_positive"):
        METRIC_IMPLEMENTATIONS["market_share"].calculate(
            {"numerator": Decimal(1), "denominator": Decimal(denominator)}
        )


def test_market_share_rejects_negative_numerator_and_returns_exact_fraction() -> None:
    calc = METRIC_IMPLEMENTATIONS["market_share"].calculate
    with pytest.raises(MetricUndefinedError, match="numerator_negative"):
        calc({"numerator": Decimal("-0.01"), "denominator": Decimal("100")})
    assert calc({"numerator": Decimal("0"), "denominator": Decimal("100")}) == Fraction(0)
    assert calc({"numerator": Decimal("250"), "denominator": Decimal("1000")}) == Fraction(1, 4)


@pytest.mark.parametrize("base", ["0", "-1"])
def test_growth_needs_positive_base(base: str) -> None:
    with pytest.raises(MetricUndefinedError, match="base_not_positive"):
        METRIC_IMPLEMENTATIONS["growth"].calculate(
            {"current": Decimal("100"), "base": Decimal(base)}
        )


def test_growth_rejects_negative_current_and_returns_exact_fraction() -> None:
    calc = METRIC_IMPLEMENTATIONS["growth"].calculate
    with pytest.raises(MetricUndefinedError, match="current_negative"):
        calc({"current": Decimal("-0.01"), "base": Decimal("100")})
    assert calc({"current": Decimal("0"), "base": Decimal("100")}) == Fraction(-1)
    assert calc({"current": Decimal("125"), "base": Decimal("100")}) == Fraction(1, 4)
    assert calc({"current": Decimal("90"), "base": Decimal("120")}) == Fraction(-1, 4)


def test_implementation_changes_need_a_new_definition_version() -> None:
    bundle, _ = _bundle_and_source()
    current = {
        (item.code, item.definition_version): sha256(
            inspect.getsource(
                METRIC_IMPLEMENTATIONS[item.implementation_key or ""].calculate
            ).encode()
        ).hexdigest()
        for item in bundle.metrics.metrics
        if item.lifecycle.value == "active"
    }
    assert current == REVIEWED_IMPLEMENTATIONS
    # These also decide the result.
    shared = sha256(inspect.getsource(MetricImplementation.value).encode()).hexdigest()
    assert shared == "30c3c758159572f2be198cd49c5b7b26e5b9339bddf74e29aa6c335e65b57751"
    assert metric_engine._YEAR == 12
    assert {key for key, item in METRIC_IMPLEMENTATIONS.items() if item.uses_month} == {
        "return_on_average_balance"
    }


@pytest.fixture
def metric() -> MetricDefinition:
    return _bundle_and_source()[0].metrics.metrics[0]


@pytest.fixture
def store(tmp_path: Path) -> LocalArtifactStore:
    return LocalArtifactStore(tmp_path)


def _input(role: str, comparability: str, value: str = "1") -> metric_runs._Input:
    return metric_runs._Input(
        role, UUID(int=1), "one_bank", date(2026, 6, 30), 1, UUID(int=2), comparability,
        Decimal(value),
    )


@pytest.mark.parametrize(
    ("loans", "deposits", "reason"),
    [("1", "0", "denominator_not_positive"), ("1e19", "0.01", "value_out_of_range")],
)
def test_value_that_cannot_be_stored_is_skipped_with_its_reason(
    metric: MetricDefinition, loans: str, deposits: str, reason: str
) -> None:
    observations, skipped = metric_runs._calculate(
        metric,
        METRIC_IMPLEMENTATIONS["loans_to_deposits"],
        [_input("denominator", "EXACT", deposits), _input("numerator", "EXACT", loans)],
        [],
    )
    assert observations == []
    assert [item.reason for item in skipped] == [reason]


def test_two_candidates_for_one_role_give_no_value(metric: MetricDefinition) -> None:
    group = [_input("denominator", "EXACT"), _input("numerator", "EXACT")]
    implementation = METRIC_IMPLEMENTATIONS["loans_to_deposits"]
    observations, skipped = metric_runs._calculate(
        metric, implementation, [*group, _input("numerator", "PROXY")], []
    )
    assert observations == []
    assert [item.reason for item in skipped] == ["ambiguous_input"]


@pytest.mark.parametrize(
    ("first", "second", "expected"),
    [("EXACT", "PROXY", "PROXY"), ("HARMONIZED", "EXACT", "HARMONIZED")],
)
def test_result_has_the_weakest_input_comparability(
    metric: MetricDefinition, first: str, second: str, expected: str
) -> None:
    observations, _ = metric_runs._calculate(
        metric,
        METRIC_IMPLEMENTATIONS["loans_to_deposits"],
        [_input("denominator", first), _input("numerator", second)],
        [],
    )
    assert [item.comparability for item in observations] == [expected]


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
        metric_runs,
        "METRIC_IMPLEMENTATIONS",
        {"loans_to_deposits": MetricImplementation(frozenset(), lambda _: Fraction(1))},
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


def test_another_mapped_scope_does_not_change_the_result(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition
) -> None:
    documents = deepcopy(_bundle_and_source()[0].model_dump(exclude_unset=True))
    sofom = "bank_with_sofom_er"
    for concept in documents["concepts"]["concepts"]:
        concept["reporting_scope_codes"] = (*concept["reporting_scope_codes"], sofom)
    mappings = documents["mappings"]["mappings"]
    documents["mappings"]["mappings"] = (
        *mappings, *({**item, "reporting_scope_code": sofom} for item in mappings)
    )
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, ConfigBundle.model_validate(documents))
        ingest_regulatory_slice(
            connection, _build_outcome(_bundle_and_source()[1]), store,
            source=_bundle_and_source()[1], git_sha=GIT_SHA,
        )
    assert _scalar(
        migrated_database_url, "select count(*) from semantic.canonical_observations_v1"
    ) == 72
    report = _calculate(migrated_database_url, metric)
    assert (report.created, report.skipped) == (12, ())


def test_open_transaction_is_refused(
    migrated_database_url: str, metric: MetricDefinition
) -> None:
    with psycopg.connect(migrated_database_url) as connection:
        connection.execute("select 1")
        with pytest.raises(MetricRunError, match="without an open transaction"):
            calculate_metric(connection, metric, git_sha=GIT_SHA)


@pytest.mark.parametrize("lock", ["mbm.definitions", "mbm.metric.loans_to_deposits"])
def test_calculation_waits_for_publishers_and_other_calculations(
    migrated_database_url: str, store: LocalArtifactStore, metric: MetricDefinition, lock: str
) -> None:
    _ingest(migrated_database_url, store)
    with psycopg.connect(migrated_database_url) as other, psycopg.connect(
        migrated_database_url, options="-c lock_timeout=200"
    ) as connection:
        other.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock,))
        with pytest.raises(MetricRunError, match="SQLSTATE 55P03"):
            calculate_metric(connection, metric, git_sha=GIT_SHA)


@pytest.mark.parametrize("changes", [1, 10])
def test_review_during_the_read_never_precedes_the_cutoff(
    migrated_database_url: str,
    store: LocalArtifactStore,
    metric: MetricDefinition,
    monkeypatch: pytest.MonkeyPatch,
    changes: int,
) -> None:
    _ingest(migrated_database_url, store)
    fact_id = _loans_fact(migrated_database_url)
    clock = metric_runs._database_clock
    reviews = 0

    def review_then_clock(connection: metric_runs.DatabaseConnection) -> object:
        nonlocal reviews
        if reviews < changes:
            _decide(migrated_database_url, fact_id, "ACCEPT" if reviews % 2 else "REVOKE")
            reviews += 1
        return clock(connection)

    monkeypatch.setattr(metric_runs, "_database_clock", review_then_clock)
    if changes == 1:
        report = _calculate(migrated_database_url, metric)
        assert (report.created, len(report.skipped)) == (11, 1)
    else:
        with pytest.raises(MetricRunError, match="kept changing"):
            _calculate(migrated_database_url, metric)
        assert _rows(migrated_database_url, SUMMARY) == [(0, 0, 0)]


def test_one_failed_metric_does_not_hide_the_next(monkeypatch: pytest.MonkeyPatch) -> None:
    bundle, _ = _bundle_and_source()
    first = bundle.metrics.metrics[0]
    second = first.model_copy(update={"code": "second_metric"})
    metrics = bundle.metrics.model_copy(update={"metrics": (first, second)})
    settings = Settings(_env_file=None, database_url="postgresql://user@localhost/none")
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(
        cli,
        "_load_reviewed_bundle",
        lambda _: (bundle.model_copy(update={"metrics": metrics}), GIT_SHA),
    )
    monkeypatch.setattr(PostgresRepository, "connection", lambda _: nullcontext())

    def calculate(_: object, item: MetricDefinition, *, git_sha: str) -> object:
        if item.code == first.code:
            raise MetricRunError("database_failed", "first failure")
        return metric_runs.MetricRunReport(UUID(int=1), "succeeded", 1, 0, ())

    monkeypatch.setattr(cli, "calculate_metric", calculate)
    result = CliRunner().invoke(cli.app, ["calculate-metrics"])
    assert result.exit_code == 1
    assert "first failure" in result.output
    assert "metric second_metric succeeded" in result.output


def _metric_by_code(code: str) -> MetricDefinition:
    return next(item for item in _bundle_and_source()[0].metrics.metrics if item.code == code)


def _backfill_two_months(
    url: str,
    store: LocalArtifactStore,
    *,
    overrides: dict[tuple[str, str, str, str], str] | None = None,
) -> None:
    bundle, source = _bundle_and_source()
    csv = _synthetic_historical_csv(("202605", "202606"), overrides=overrides)
    with psycopg.connect(url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=("202605", "202606"),
        )


def _total_fact_id(url: str, concept_code: str, period_end: str) -> int:
    fact_id = _scalar(
        url,
        "select o.reported_fact_id from semantic.canonical_observations_v2 o "
        "join registry.institutions i using (institution_id) "
        "where i.institution_code = 'banca_multiple_total' "
        "and o.concept_code = %s and o.period_end = %s::date",
        (concept_code, period_end),
    )
    assert isinstance(fact_id, int)
    return fact_id


def test_market_share_exact_numbers_lineage_and_no_observation_for_total(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    overrides = {
        ("202606", "040012", "40100185", "130"): "2500000000.0",
        ("202606", "5", "40100185", "130"): "10000000000.0",
        ("202606", "040012", "40100085", "130"): "1000000000.0",
        ("202606", "5", "40100085", "130"): "3000000000.0",
    }
    _backfill_two_months(migrated_database_url, store, overrides=overrides)

    for code in ("loans_to_deposits", "loans_market_share", "deposits_market_share"):
        report = _calculate(migrated_database_url, _metric_by_code(code))
        assert (report.status, report.created, report.reused, report.skipped) == (
            "succeeded",
            8,
            0,
            (),
        )

    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from metrics.metric_observations o "
            "join registry.institutions i using (institution_id) "
            "where i.institution_code = 'banca_multiple_total'",
        )
        == 0
    )

    loans_value = _scalar(
        migrated_database_url,
        "select o.metric_value from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "join registry.institutions i using (institution_id) "
        "where d.metric_code = 'loans_market_share' "
        "and i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30'",
    )
    assert loans_value == Decimal("0.250000000000000000")

    deposits_value = _scalar(
        migrated_database_url,
        "select o.metric_value from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "join registry.institutions i using (institution_id) "
        "where d.metric_code = 'deposits_market_share' "
        "and i.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30'",
    )
    assert deposits_value == Decimal("0.333333333333333333")

    total_loans_fact = _total_fact_id(migrated_database_url, "gross_loans", "2026-06-30")
    lineage = _rows(
        migrated_database_url,
        "select inp.input_role, fi.institution_code, inp.reported_fact_id "
        "from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "join registry.institutions si on si.institution_id = o.institution_id "
        "join metrics.metric_observation_inputs inp using (metric_observation_id) "
        "join reported.reported_facts f using (reported_fact_id) "
        "join registry.regulatory_registrations reg using (regulatory_registration_id) "
        "join registry.institutions fi on fi.institution_id = reg.institution_id "
        "where d.metric_code = 'loans_market_share' "
        "and si.institution_code = 'bbva_mexico' and o.period_end = date '2026-06-30' "
        "order by inp.input_role",
    )
    assert lineage == [
        ("denominator", "banca_multiple_total", total_loans_fact),
        ("numerator", "bbva_mexico", _loans_fact(migrated_database_url)),
    ]


def test_missing_total_skips_each_bank_as_missing_input(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    _backfill_two_months(migrated_database_url, store)
    total_june = _total_fact_id(migrated_database_url, "gross_loans", "2026-06-30")
    _decide(migrated_database_url, total_june, "REVOKE")

    loans_share = _metric_by_code("loans_market_share")
    report = _calculate(migrated_database_url, loans_share)
    assert (report.status, report.created, report.reused) == ("succeeded", 4, 0)
    assert report.skipped == (
        SkippedMetric("banco_azteca", date(2026, 6, 30), "missing_input"),
        SkippedMetric("banorte", date(2026, 6, 30), "missing_input"),
        SkippedMetric("banregio", date(2026, 6, 30), "missing_input"),
        SkippedMetric("bbva_mexico", date(2026, 6, 30), "missing_input"),
    )


def test_total_alone_in_a_month_creates_no_candidate_or_gap(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    bundle, source = _bundle_and_source()
    csv = _synthetic_historical_csv(("202606",))
    with psycopg.connect(migrated_database_url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=("202606",),
        )
    bank_loan_facts = _rows(
        migrated_database_url,
        "select o.reported_fact_id from semantic.canonical_observations_v2 o "
        "join registry.institutions i using (institution_id) "
        "where o.concept_code = 'gross_loans' and i.institution_code <> 'banca_multiple_total'",
    )
    for (fact_id,) in bank_loan_facts:
        assert isinstance(fact_id, int)
        _decide(migrated_database_url, fact_id, "REVOKE")

    report = _calculate(migrated_database_url, _metric_by_code("loans_market_share"))
    assert (report.status, report.created, report.reused, report.skipped) == (
        "no_change",
        0,
        0,
        (),
    )
    assert _scalar(migrated_database_url, "select count(*) from audit.open_quality_issues") == 0


def _backfill_periods(
    url: str,
    store: LocalArtifactStore,
    periods: tuple[str, ...],
    *,
    later_period: str,
    overrides: dict[tuple[str, str, str, str], str] | None = None,
) -> None:
    bundle, source = _bundle_and_source()
    csv = _synthetic_historical_csv(periods, later_period=later_period, overrides=overrides)
    with psycopg.connect(url) as connection:
        _publish(connection, bundle)
        run_backfill(
            connection,
            _build_outcome(
                source,
                historical_csv=csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=periods,
        )


def _canonical_fact_id(
    url: str, institution_code: str, concept_code: str, period_end: str
) -> int:
    fact_id = _scalar(
        url,
        "select o.reported_fact_id from semantic.canonical_observations_v2 o "
        "join registry.institutions i using (institution_id) "
        "where i.institution_code = %s and o.concept_code = %s and o.period_end = %s::date",
        (institution_code, concept_code, period_end),
    )
    assert isinstance(fact_id, int)
    return fact_id


def test_growth_exact_numbers_lineage_leap_year_and_existing_metrics_unchanged(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    overrides = {
        ("202302", "040012", "40100185", "130"): "1000.0",
        ("202402", "040012", "40100185", "130"): "1250.0",
        ("202502", "040012", "40100185", "130"): "1000.0",
        ("202302", "040012", "40100085", "130"): "3000.0",
        ("202402", "040012", "40100085", "130"): "4000.0",
    }
    _backfill_periods(
        migrated_database_url,
        store,
        ("202302", "202402", "202502"),
        later_period="202503",
        overrides=overrides,
    )

    for code in ("loans_yoy_growth", "deposits_yoy_growth"):
        report = _calculate(migrated_database_url, _metric_by_code(code))
        assert (report.status, report.created, report.reused, report.skipped) == (
            "succeeded",
            8,
            0,
            (),
        )

    assert _scalar(migrated_database_url, "select count(*) from audit.open_quality_issues") == 0

    def stored_value(metric_code: str, period_end: str) -> object:
        return _scalar(
            migrated_database_url,
            "select o.metric_value from metrics.metric_observations o "
            "join metrics.metric_definition_versions v using (metric_definition_version_id) "
            "join metrics.metric_definitions d using (metric_definition_id) "
            "join registry.institutions i using (institution_id) "
            "where d.metric_code = %s and i.institution_code = 'bbva_mexico' "
            "and o.period_end = %s::date",
            (metric_code, period_end),
        )

    assert stored_value("loans_yoy_growth", "2024-02-29") == Decimal("0.250000000000000000")
    assert stored_value("loans_yoy_growth", "2025-02-28") == Decimal("-0.200000000000000000")
    assert stored_value("deposits_yoy_growth", "2024-02-29") == Decimal("0.333333333333333333")

    fact_2023 = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "gross_loans", "2023-02-28"
    )
    fact_2024 = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "gross_loans", "2024-02-29"
    )
    fact_2025 = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "gross_loans", "2025-02-28"
    )

    for obs_period, expected_base, expected_current in (
        ("2024-02-29", (fact_2023, date(2023, 2, 28)), (fact_2024, date(2024, 2, 29))),
        ("2025-02-28", (fact_2024, date(2024, 2, 29)), (fact_2025, date(2025, 2, 28))),
    ):
        lineage = _rows(
            migrated_database_url,
            "select inp.input_role, inp.reported_fact_id, f.period_end "
            "from metrics.metric_observations o "
            "join metrics.metric_definition_versions v using (metric_definition_version_id) "
            "join metrics.metric_definitions d using (metric_definition_id) "
            "join registry.institutions i using (institution_id) "
            "join metrics.metric_observation_inputs inp using (metric_observation_id) "
            "join reported.reported_facts f using (reported_fact_id) "
            "where d.metric_code = 'loans_yoy_growth' "
            "and i.institution_code = 'bbva_mexico' and o.period_end = %s::date "
            "order by inp.input_role",
            (obs_period,),
        )
        assert lineage == [
            ("base", *expected_base),
            ("current", *expected_current),
        ]

    # Existing metrics without offsets remain unchanged across the same three months.
    for code in ("loans_to_deposits", "loans_market_share", "deposits_market_share"):
        report = _calculate(migrated_database_url, _metric_by_code(code))
        assert (report.status, report.created, report.reused, report.skipped) == (
            "succeeded",
            12,
            0,
            (),
        )


def test_growth_first_twelve_months_create_no_gap_issues(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    periods = period_window("202201", "202302")
    _backfill_periods(migrated_database_url, store, periods, later_period="202303")

    report = _calculate(migrated_database_url, _metric_by_code("loans_yoy_growth"))
    assert (report.status, report.created, report.reused, report.skipped) == (
        "succeeded",
        8,
        0,
        (),
    )
    assert _rows(
        migrated_database_url,
        "select distinct o.period_end from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "join metrics.metric_definitions d using (metric_definition_id) "
        "where d.metric_code = 'loans_yoy_growth' order by 1",
    ) == [(date(2023, 1, 31),), (date(2023, 2, 28),)]
    assert _scalar(migrated_database_url, "select count(*) from audit.open_quality_issues") == 0


def test_growth_missing_base_inside_history_gives_gap_for_that_bank_only(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    _backfill_periods(
        migrated_database_url,
        store,
        ("202201", "202202", "202301", "202302"),
        later_period="202303",
    )
    missing_base = _canonical_fact_id(
        migrated_database_url, "bbva_mexico", "gross_loans", "2022-02-28"
    )
    _decide(migrated_database_url, missing_base, "REVOKE")

    report = _calculate(migrated_database_url, _metric_by_code("loans_yoy_growth"))
    assert (report.status, report.created, report.reused) == ("succeeded", 7, 0)
    assert report.skipped == (SkippedMetric("bbva_mexico", date(2023, 2, 28), "missing_input"),)
    with psycopg.connect(migrated_database_url) as connection:
        issues = list_open_issues(connection)
    assert [(item.severity, item.code, item.details) for item in issues] == [
        (
            "WARNING",
            "missing_input",
            {
                "metric_code": "loans_yoy_growth",
                "institution_code": "bbva_mexico",
                "period_end": "2023-02-28",
            },
        )
    ]


def test_growth_zero_negative_base_and_negative_current_are_skipped(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    overrides = {
        ("202305", "040012", "40100185", "130"): "0.0",
        ("202306", "040072", "40100185", "130"): "-50.0",
        ("202406", "040058", "40100185", "130"): "-10.0",
    }
    _backfill_periods(
        migrated_database_url,
        store,
        ("202305", "202306", "202405", "202406"),
        later_period="202407",
        overrides=overrides,
    )

    report = _calculate(migrated_database_url, _metric_by_code("loans_yoy_growth"))
    assert (report.status, report.created, report.reused) == ("succeeded", 5, 0)
    assert report.skipped == (
        SkippedMetric("banorte", date(2024, 6, 30), "base_not_positive"),
        SkippedMetric("banregio", date(2024, 6, 30), "current_negative"),
        SkippedMetric("bbva_mexico", date(2024, 5, 31), "base_not_positive"),
    )


def test_institution_with_both_bank_and_aggregate_registration_is_not_a_subject(
    migrated_database_url: str,
    store: LocalArtifactStore,
) -> None:
    _backfill_two_months(migrated_database_url, store)
    with psycopg.connect(migrated_database_url) as connection, connection.transaction():
        connection.execute(
            "insert into registry.regulatory_registrations ("
            "institution_id, institution_definition_version_id, regulator_id, "
            "registration_type, registration_code, valid_from, valid_to"
            ") select "
            "reg.institution_id, reg.institution_definition_version_id, reg.regulator_id, "
            "'cnbv_aggregate_code', '99', date '2026-06-01', date '2026-06-30' "
            "from registry.regulatory_registrations as reg "
            "join registry.institutions as inst using (institution_id) "
            "where inst.institution_code = 'bbva_mexico'"
        )

    report = _calculate(migrated_database_url, _metric_by_code("loans_to_deposits"))
    assert (report.status, report.created, report.reused, report.skipped) == (
        "succeeded",
        7,
        0,
        (),
    )
    assert _rows(
        migrated_database_url,
        "select o.period_end from metrics.metric_observations as o "
        "join registry.institutions as i using (institution_id) "
        "where i.institution_code = 'bbva_mexico' order by o.period_end",
    ) == [(date(2026, 5, 31),)]
    assert (
        _scalar(
            migrated_database_url,
            "select count(*) from metrics.metric_observations as o "
            "join registry.institutions as i using (institution_id) "
            "where i.institution_code = 'banca_multiple_total'",
        )
        == 0
    )

    # A month where only the dual-registered bank and the total have facts does not open.
    other_june_loans = _rows(
        migrated_database_url,
        "select o.reported_fact_id from semantic.canonical_observations_v2 as o "
        "join registry.institutions as i using (institution_id) "
        "where o.concept_code = 'gross_loans' and o.period_end = date '2026-06-30' "
        "and i.institution_code not in ('bbva_mexico', 'banca_multiple_total')",
    )
    for (fact_id,) in other_june_loans:
        assert isinstance(fact_id, int)
        _decide(migrated_database_url, fact_id, "REVOKE")

    share_report = _calculate(migrated_database_url, _metric_by_code("loans_market_share"))
    assert (
        share_report.status,
        share_report.created,
        share_report.reused,
        share_report.skipped,
    ) == ("succeeded", 4, 0, ())
    assert _scalar(migrated_database_url, "select count(*) from audit.open_quality_issues") == 0
