"""Integration tests for the versioned metric engine schema (ADR 0013)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from hashlib import sha256
from pathlib import Path
from uuid import UUID

import psycopg
import pytest
from psycopg import errors, sql
from test_backfill import _synthetic_concept_catalog_csv, _synthetic_historical_csv
from test_regulatory_slice import (
    FIXTURE_DIR,
    GIT_SHA,
    OBSERVED_AT,
    _build_outcome,
    _bundle_and_source,
    _publish,
    _rewrite_csv,
)

from mx_bank_monitor.config.models import SourceDefinition
from mx_bank_monitor.ingestion.artifacts import LocalArtifactStore
from mx_bank_monitor.persistence.backfill import run_backfill
from mx_bank_monitor.persistence.regulatory_slice import (
    ingest_regulatory_slice,
    record_human_decision,
)

pytestmark = pytest.mark.usefixtures("first_reviewed_banks")

DEF_HASH = "b" * 64
Q18 = Decimal("1e-18")
INSTITUTION = "bbva_mexico"
PERIOD = date(2026, 6, 30)
OTHER_PERIOD = date(2026, 5, 31)
DECIMAL_ERR = "metric value has more decimal places than its definition declares"
INPUT_COUNT_ERR = "metric observation must store exactly one input per declared role"
TERMINAL_ERR = "terminal calculation run is immutable"
SET_RUNNING = "update metrics.calculation_runs set status = 'running' where calculation_run_id = %s"
METRICS_TABLES = frozenset({
    "calculation_runs", "metric_definition_version_inputs", "metric_definition_versions",
    "metric_definitions", "metric_observation_inputs", "metric_observations",
})
METRICS_FUNCTIONS = frozenset({
    "enforce_calculation_run_lifecycle", "enforce_metric_observation_input_insert",
    "enforce_metric_observation_insert", "reject_metric_mutation",
    "verify_metric_definition_inputs", "verify_metric_observation_inputs",
})
type Connection = psycopg.Connection[tuple[object, ...]]


@dataclass(frozen=True, slots=True)
class CanonicalFact:
    reported_fact_id: int
    institution_id: UUID
    concept_mapping_version_id: UUID
    comparability: str
    canonical_value: Decimal


@dataclass(frozen=True, slots=True)
class InputSpec:
    role: str
    ordinal: int
    reported_fact_id: int
    concept_mapping_version_id: UUID


@dataclass(frozen=True, slots=True)
class MetricEnv:
    database_url: str
    store: LocalArtifactStore
    source: SourceDefinition
    scopes: dict[str, UUID]
    concepts: dict[str, UUID]
    metric_definition_id: UUID
    metric_version_id: UUID
    canonical: dict[tuple[str, str, date], CanonicalFact]

    def specs(
        self, institution: str = INSTITUTION, period_end: date = PERIOD
    ) -> tuple[CanonicalFact, CanonicalFact, InputSpec, InputSpec]:
        num = self.canonical[(institution, "gross_loans", period_end)]
        den = self.canonical[(institution, "traditional_deposits", period_end)]
        return (
            num, den,
            InputSpec("numerator", 1, num.reported_fact_id, num.concept_mapping_version_id),
            InputSpec("denominator", 1, den.reported_fact_id, den.concept_mapping_version_id),
        )


def _input_set_hash(inputs: Sequence[InputSpec]) -> str:
    ordered = sorted(inputs, key=lambda i: (i.role.encode("utf-8"), i.ordinal))
    lines = (
        f"{i.role}:{i.ordinal}:{i.reported_fact_id}:{i.concept_mapping_version_id}" for i in ordered
    )
    return sha256("\n".join(lines).encode("utf-8")).hexdigest()


def _fetch_uuid(conn: Connection, query: str, params: tuple[object, ...] = ()) -> UUID:
    row = conn.execute(query.encode("utf-8"), params).fetchone()
    assert row is not None and isinstance(row[0], UUID)
    return row[0]


def _id_map(conn: Connection, query: str) -> dict[str, UUID]:
    rows = conn.execute(query.encode("utf-8"))
    return {c: i for c, i in rows if isinstance(c, str) and isinstance(i, UUID)}


def _load_canonical(database_url: str) -> dict[tuple[str, str, date], CanonicalFact]:
    with psycopg.connect(database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        rows = conn.execute(
            "select i.institution_code, o.concept_code, o.period_end, o.reported_fact_id, "
            "o.institution_id, o.concept_mapping_version_id, o.comparability, o.canonical_value "
            "from semantic.canonical_observations_v1 as o join registry.institutions as i "
            "using (institution_id)"
        ).fetchall()
    out: dict[tuple[str, str, date], CanonicalFact] = {}
    for inst, concept, period, fact_id, inst_id, map_id, comp, val in rows:
        assert isinstance(inst, str) and isinstance(concept, str) and isinstance(period, date)
        assert isinstance(fact_id, int) and isinstance(inst_id, UUID) and isinstance(map_id, UUID)
        assert isinstance(comp, str) and isinstance(val, Decimal)
        out[(inst, concept, period)] = CanonicalFact(fact_id, inst_id, map_id, comp, val)
    return out


def _insert_version(
    conn: Connection, def_id: UUID, version: int, scope_id: UUID, concepts: dict[str, UUID],
    lifecycle: str = "active", key: str | None = "loans_to_deposits", places: int = 18,
    input_count: int = 2,
) -> UUID:
    vid = _fetch_uuid(
        conn, "insert into metrics.metric_definition_versions (metric_definition_id, "
        "definition_version, label, methodology_description, lifecycle, implementation_key, "
        "reporting_scope_rule, reporting_scope_id, frequency, output_unit_code, display_format, "
        "display_decimal_places, rounding_mode, calculation_decimal_places, input_count, "
        "definition_snapshot, "
        "definition_hash, git_sha) values (%s, %s, %s, 'Gross loans / deposits.', %s, %s, 'exact', "
        "%s, 'monthly', 'ratio', 'percent', 2, 'ROUND_HALF_EVEN', %s, %s, '{}'::jsonb, %s, %s) "
        "returning metric_definition_version_id",
        (def_id, version, f"Loans to deposits v{version}", lifecycle, key, scope_id, places,
         input_count, DEF_HASH, GIT_SHA),
    )
    for role, code in (("numerator", "gross_loans"), ("denominator", "traditional_deposits")):
        conn.execute(
            "insert into metrics.metric_definition_version_inputs (metric_definition_version_id, "
            "input_role, canonical_concept_id, reporting_scope_id) values (%s, %s, %s, %s)",
            (vid, role, concepts[code], scope_id),
        )
    return vid


def _add_v2(
    env: MetricEnv, lifecycle: str = "active", key: str | None = "loans_to_deposits",
    places: int = 18,
) -> UUID:
    sid = env.scopes["individual_legal_entity"]
    with psycopg.connect(env.database_url) as conn, conn.transaction():
        return _insert_version(conn, env.metric_definition_id, 2, sid, env.concepts,
                               lifecycle, key, places)


def _finish_run(conn: Connection, run_id: UUID, status: str) -> None:
    err = ("calculation_failed", "Run failed.") if status == "failed" else (None, None)
    conn.execute(
        "update metrics.calculation_runs set status = %s, error_code = %s, error_summary = %s "
        "where calculation_run_id = %s", (status, *err, run_id),
    )


def _create_run(conn: Connection, target: str = "running") -> UUID:
    run_id = _fetch_uuid(
        conn, "insert into metrics.calculation_runs (purpose, parameters, knowledge_cutoff, "
        "git_sha) values ('test', '{}'::jsonb, clock_timestamp() - interval '1 second', %s) "
        "returning calculation_run_id", (GIT_SHA,),
    )
    if target != "pending":
        conn.execute(SET_RUNNING, (run_id,))
    if target not in {"pending", "running"}:
        _finish_run(conn, run_id, target)
    return run_id


def _write_observation(
    env: MetricEnv, *, institution: str = INSTITUTION, period_end: date = PERIOD,
    metric_version_id: UUID | None = None, metric_value: Decimal | None = None,
    comparability: str | None = None, inputs: Sequence[InputSpec] | None = None,
    input_set_hash: str | None = None, predecessor_id: int | None = None,
    run_id: UUID | None = None, final_run_status: str | None = "succeeded",
    before_commit: Callable[[], None] | None = None,
) -> tuple[UUID, int]:
    num, den, num_spec, den_spec = env.specs(institution, period_end)
    chosen = (num_spec, den_spec) if inputs is None else tuple(inputs)
    digest = _input_set_hash(chosen) if input_set_hash is None else input_set_hash
    val = (
        metric_value if metric_value is not None
        else (num.canonical_value / den.canonical_value).quantize(Q18, ROUND_HALF_EVEN)
    )
    with psycopg.connect(env.database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        active_run = _create_run(conn) if run_id is None else run_id
        row = conn.execute(
            "insert into metrics.metric_observations (metric_definition_version_id, "
            "reporting_scope_id, institution_id, period_end, metric_value, comparability, "
            "input_set_hash, calculation_run_id, predecessor_metric_observation_id) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning metric_observation_id",
            (env.metric_version_id if metric_version_id is None else metric_version_id,
             env.scopes["individual_legal_entity"], num.institution_id, period_end, val,
             num.comparability if comparability is None else comparability, digest,
             active_run, predecessor_id),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        obs_id = row[0]
        for i in chosen:
            conn.execute(
                "insert into metrics.metric_observation_inputs (metric_observation_id, input_role, "
                "input_ordinal, reported_fact_id, concept_mapping_version_id) "
                "values (%s, %s, %s, %s, %s)",
                (obs_id, i.role, i.ordinal, i.reported_fact_id, i.concept_mapping_version_id),
            )
        if final_run_status is not None:
            _finish_run(conn, active_run, final_run_status)
        if before_commit is not None:
            before_commit()
    return active_run, obs_id


@pytest.fixture
def seeded_env(migrated_database_url: str, tmp_path: Path) -> MetricEnv:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    with psycopg.connect(migrated_database_url) as conn:
        _publish(conn, bundle)
        report = ingest_regulatory_slice(
            conn, _build_outcome(source), store, source=source, git_sha=GIT_SHA
        )
        assert report.facts_accepted == 72
        with conn.transaction():
            scopes = _id_map(conn, "select scope_code, reporting_scope_id "
                             "from registry.reporting_scopes")
            concepts = _id_map(conn, "select concept_code, canonical_concept_id "
                               "from semantic.canonical_concepts")
            def_id = _fetch_uuid(conn, "insert into metrics.metric_definitions (metric_code) "
                                 "values ('schema_test_metric') returning metric_definition_id")
            vid = _insert_version(conn, def_id, 1, scopes["individual_legal_entity"], concepts)
    canonical = _load_canonical(migrated_database_url)
    assert len(canonical) == 36
    return MetricEnv(migrated_database_url, store, source, scopes, concepts, def_id, vid, canonical)


def test_valid_path_as_service_role(seeded_env: MetricEnv) -> None:
    num, den, num_spec, den_spec = seeded_env.specs()
    expected = (num.canonical_value / den.canonical_value).quantize(Q18, ROUND_HALF_EVEN)
    expected_hash = _input_set_hash((num_spec, den_spec))
    with psycopg.connect(seeded_env.database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        pending = conn.execute(
            "insert into metrics.calculation_runs (purpose, parameters, knowledge_cutoff, git_sha) "
            "values ('test', '{}'::jsonb, clock_timestamp() - interval '1 second', %s) returning "
            "calculation_run_id, status, started_at, completed_at, observations_created_count",
            (GIT_SHA,),
        ).fetchone()
        assert pending is not None and isinstance(pending[0], UUID)
        assert pending[1:] == ("pending", None, None, 0)
        run_id = pending[0]
        running = conn.execute(
            "update metrics.calculation_runs set status = 'running' where calculation_run_id = %s "
            "returning status, started_at is not null, completed_at, observations_created_count",
            (run_id,),
        ).fetchone()
        assert running == ("running", True, None, 0)
    _, obs_id = _write_observation(seeded_env, run_id=run_id)
    with psycopg.connect(seeded_env.database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        stored = conn.execute(
            "select o.metric_value, o.input_set_hash, o.comparability, r.status, "
            "r.started_at is not null, r.completed_at is not null, r.observations_created_count, "
            "(select count(*) from metrics.metric_observation_inputs as i "
            "where i.metric_observation_id = o.metric_observation_id) "
            "from metrics.metric_observations as o join metrics.calculation_runs as r "
            "using (calculation_run_id) where o.metric_observation_id = %s", (obs_id,),
        ).fetchone()
    assert stored is not None and isinstance(stored[0], Decimal)
    assert stored == (expected, expected_hash, "EXACT", "succeeded", True, True, 1, 2)


def test_duplicate_inputs_violate_identity_key(seeded_env: MetricEnv) -> None:
    _write_observation(seeded_env)
    with pytest.raises(errors.UniqueViolation) as exc:
        _write_observation(seeded_env)
    assert exc.value.diag.constraint_name == "metric_observations_identity_key"


def test_mixed_scope_input_and_unexecutable_active_version_refused(seeded_env: MetricEnv) -> None:
    with psycopg.connect(seeded_env.database_url) as conn, pytest.raises(
        errors.ForeignKeyViolation
    ) as fk, conn.transaction():
        conn.execute(
            "insert into metrics.metric_definition_version_inputs (metric_definition_version_id, "
            "input_role, canonical_concept_id, reporting_scope_id) values (%s, 'mixed', %s, %s)",
            (seeded_env.metric_version_id, seeded_env.concepts["gross_loans"],
             seeded_env.scopes["bank_with_sofom_er"]),
        )
    assert fk.value.diag.constraint_name == "metric_definition_version_inputs_version_scope_fkey"
    with pytest.raises(errors.CheckViolation) as chk:
        _add_v2(seeded_env, lifecycle="active", key=None)
    assert chk.value.diag.constraint_name == "metric_definition_versions_active_is_executable"


@pytest.mark.parametrize(
    "case",
    ["undeclared_role", "swapped_roles", "other_institution",
     "other_period", "sofom_scope_fact", "other_concept_mapping"],
)
def test_invalid_input_refused_on_insert(seeded_env: MetricEnv, case: str) -> None:
    _, _, num, den = seeded_env.specs()
    if case == "sofom_scope_fact":
        with psycopg.connect(seeded_env.database_url) as conn, conn.transaction():
            conn.execute("set local role service_role")
            row = conn.execute(
                "select f.reported_fact_id from reported.reported_facts as f "
                "join reported.reported_facts as o on o.reported_fact_id = %s "
                "where f.regulatory_registration_id = o.regulatory_registration_id "
                "and f.regulatory_concept_id = o.regulatory_concept_id "
                "and f.period_end = o.period_end and f.reporting_scope_id = %s",
                (num.reported_fact_id, seeded_env.scopes["bank_with_sofom_er"]),
            ).fetchone()
        assert row is not None and isinstance(row[0], int)
        bad = (replace(num, reported_fact_id=row[0]), den)
    else:
        inst_id = seeded_env.canonical[("banorte", "gross_loans", PERIOD)].reported_fact_id
        per_id = seeded_env.canonical[(INSTITUTION, "gross_loans", OTHER_PERIOD)].reported_fact_id
        bad = {
            "undeclared_role": (replace(num, role="other_role"), den),
            "swapped_roles": (replace(den, role="numerator"), replace(num, role="denominator")),
            "other_institution": (replace(num, reported_fact_id=inst_id), den),
            "other_period": (replace(num, reported_fact_id=per_id), den),
            "other_concept_mapping": (
                replace(num, concept_mapping_version_id=den.concept_mapping_version_id), den
            ),
        }[case]
    with pytest.raises(errors.RaiseException) as exc:
        _write_observation(seeded_env, inputs=bad)
    msg = "metric input does not match the declared input contract"
    assert exc.value.diag.message_primary == msg


@pytest.mark.parametrize(
    ("case", "expected_message"),
    [
        ("no_inputs", INPUT_COUNT_ERR), ("missing_input", INPUT_COUNT_ERR),
        ("extra_ordinal_2", INPUT_COUNT_ERR),
        ("false_hash", "metric observation input_set_hash does not match its stored inputs"),
        ("false_comparability", "metric observation must carry its weakest input comparability"),
    ],
)
def test_invalid_observation_refused_at_commit(
    seeded_env: MetricEnv, case: str, expected_message: str
) -> None:
    _, _, num, den = seeded_env.specs()
    stage: list[str] = []
    inputs_arg: Sequence[InputSpec] | None = {
        "no_inputs": (), "missing_input": (num,),
        "extra_ordinal_2": (num, den, replace(num, ordinal=2)),
    }.get(case)
    with pytest.raises(errors.RaiseException) as exc:
        _write_observation(
            seeded_env, inputs=inputs_arg,
            input_set_hash="0" * 64 if case == "false_hash" else None,
            comparability="HARMONIZED" if case == "false_comparability" else None,
            before_commit=lambda: stage.append("ready"),
        )
    assert stage == ["ready"] and exc.value.diag.message_primary == expected_message


@pytest.mark.parametrize(
    ("places", "bad_value", "err_cls", "want"),
    [
        (18, Decimal("NaN"), errors.CheckViolation, "metric_observations_value_domain"),
        (18, Decimal("Infinity"), errors.CheckViolation, "metric_observations_value_domain"),
        (18, Decimal("-Infinity"), errors.CheckViolation, "metric_observations_value_domain"),
        (18, Decimal("1e20"), errors.CheckViolation, "metric_observations_value_domain"),
        (18, Decimal("0." + "1" * 19), errors.RaiseException, DECIMAL_ERR),
        (4, Decimal("1.12345"), errors.RaiseException, DECIMAL_ERR),
    ],
)
def test_invalid_metric_value_refused(
    seeded_env: MetricEnv, places: int, bad_value: Decimal,
    err_cls: type[errors.DatabaseError], want: str,
) -> None:
    vid = seeded_env.metric_version_id if places == 18 else _add_v2(seeded_env, places=places)
    with pytest.raises(err_cls) as exc:
        _write_observation(seeded_env, metric_version_id=vid, metric_value=bad_value)
    d = exc.value.diag
    assert (d.constraint_name if err_cls is errors.CheckViolation else d.message_primary) == want


@pytest.mark.parametrize("run_status", ["pending", "succeeded", "failed", "no_change"])
def test_observation_refused_for_non_running_run(seeded_env: MetricEnv, run_status: str) -> None:
    with psycopg.connect(seeded_env.database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        run_id = _create_run(conn, run_status)
    with pytest.raises(errors.RaiseException) as exc:
        _write_observation(seeded_env, run_id=run_id, final_run_status=None)
    assert exc.value.diag.message_primary == "metric observation requires a running calculation run"


def test_observation_refused_for_draft_definition_version(seeded_env: MetricEnv) -> None:
    draft_id = _add_v2(seeded_env, lifecycle="draft", key=None)
    with pytest.raises(errors.RaiseException) as exc:
        _write_observation(seeded_env, metric_version_id=draft_id)
    assert exc.value.diag.message_primary == (
        "metric observation requires an active metric definition version"
    )


@pytest.mark.parametrize(
    ("initial", "as_service", "statement", "expected"),
    [
        (None, False,
         "insert into metrics.calculation_runs (purpose, knowledge_cutoff, git_sha, status) "
         "values ('test', clock_timestamp() - interval '1 second', %s, 'running')",
         "calculation run must be inserted in canonical pending state"),
        (None, True,
         "insert into metrics.calculation_runs (purpose, knowledge_cutoff, git_sha) "
         "values ('test', clock_timestamp() + interval '1 day', %s)",
         "calculation run cannot know the future"),
        ("pending", True,
         "update metrics.calculation_runs set status = 'succeeded' where calculation_run_id = %s",
         "invalid calculation run status transition"),
        ("succeeded", True, SET_RUNNING, TERMINAL_ERR),
        ("failed", True, SET_RUNNING, TERMINAL_ERR),
        ("no_change", True, SET_RUNNING, TERMINAL_ERR),
        ("pending", False,
         "update metrics.calculation_runs set purpose = 'backfill' where calculation_run_id = %s",
         "calculation run creation fields are immutable"),
    ],
)
def test_run_lifecycle_trigger_rejections(
    migrated_database_url: str, initial: str | None, as_service: bool,
    statement: str, expected: str,
) -> None:
    with psycopg.connect(migrated_database_url) as conn:
        param: object = GIT_SHA
        if initial is not None:
            with conn.transaction():
                conn.execute("set local role service_role")
                param = _create_run(conn, initial)
        with pytest.raises(errors.RaiseException) as exc, conn.transaction():
            if as_service:
                conn.execute("set local role service_role")
            conn.execute(statement.encode("utf-8"), (param,))
    assert exc.value.diag.message_primary == expected


@pytest.mark.parametrize("terminal_status", ["failed", "no_change"])
def test_non_succeeded_run_with_stored_observation_refused(
    seeded_env: MetricEnv, terminal_status: str
) -> None:
    with pytest.raises(errors.CheckViolation) as exc:
        _write_observation(seeded_env, final_run_status=terminal_status)
    assert exc.value.diag.constraint_name == "calculation_runs_created_count_matches_status"


def test_predecessor_same_series_accepted_and_other_period_refused(seeded_env: MetricEnv) -> None:
    _, first_id = _write_observation(seeded_env)
    with pytest.raises(errors.ForeignKeyViolation) as exc:
        _write_observation(seeded_env, period_end=OTHER_PERIOD, predecessor_id=first_id)
    assert exc.value.diag.constraint_name == "metric_observations_predecessor_fkey"

    old = '40,40100185,"040012","202606",130,2196534521928.73'
    new = '40,40100185,"040012","202606",130,2196534521999.99'
    revised = _rewrite_csv(
        (FIXTURE_DIR / "sh_datos_40.fixture.csv").read_bytes(),
        lambda lines: [new if line == old else line for line in lines],
    )
    outcome = _build_outcome(
        seeded_env.source, historical_csv=revised, observed_at=OBSERVED_AT + timedelta(days=1)
    )
    with psycopg.connect(seeded_env.database_url) as conn:
        report = ingest_regulatory_slice(
            conn, outcome, seeded_env.store, source=seeded_env.source, git_sha=GIT_SHA
        )
        assert report.facts_inserted == 1
        with conn.transaction():
            row = conn.execute(
                "select reported_fact_id from reported.reported_facts where ingestion_run_id = %s",
                (report.ingestion_run_id,),
            ).fetchone()
        assert row is not None and isinstance(row[0], int)
        record_human_decision(
            conn, reported_fact_id=row[0], decision="ACCEPT", actor_key="analyst_one",
            reason="Verified revised CNBV loan balance.", expected_head_decision_id=None,
        )
    updated = replace(seeded_env, canonical=_load_canonical(seeded_env.database_url))
    key = (INSTITUTION, "gross_loans", PERIOD)
    assert updated.canonical[key].reported_fact_id != seeded_env.canonical[key].reported_fact_id
    _, second_id = _write_observation(updated, predecessor_id=first_id)
    assert second_id > first_id
    with psycopg.connect(seeded_env.database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        assert conn.execute(
            "select predecessor_metric_observation_id from metrics.metric_observations "
            "where metric_observation_id = %s", (second_id,),
        ).fetchone() == (first_id,)


@pytest.mark.parametrize(
    ("table", "update_clause"),
    [
        ("metric_definitions", "set metric_code = 'renamed'"),
        ("metric_definition_versions", "set label = 'Renamed'"),
        ("metric_definition_version_inputs", "set input_role = 'renamed'"),
        ("metric_observations", "set comparability = 'PROXY'"),
        ("metric_observation_inputs", "set input_ordinal = 2"),
    ],
)
@pytest.mark.parametrize("operation", ["update", "delete"])
def test_append_only_tables_reject_update_and_delete(
    seeded_env: MetricEnv, table: str, update_clause: str, operation: str
) -> None:
    _write_observation(seeded_env)
    stmt = f"update metrics.{table} {update_clause}" if operation == "update" else (
        f"delete from metrics.{table}"
    )
    with psycopg.connect(seeded_env.database_url) as conn, pytest.raises(
        errors.RaiseException
    ) as exc, conn.transaction():
        conn.execute(stmt.encode("utf-8"))
    assert exc.value.diag.message_primary == f"{table} is append-only"


@pytest.mark.parametrize(
    "statement",
    [
        "insert into metrics.metric_definitions (metric_code) values ('blocked_metric')",
        "insert into metrics.metric_definition_versions default values",
        "insert into metrics.metric_definition_version_inputs default values",
        "update metrics.metric_observations set comparability = 'PROXY'",
        "delete from metrics.metric_observations",
        "update metrics.metric_observation_inputs set input_ordinal = 2",
        "delete from metrics.metric_observation_inputs",
        "update metrics.calculation_runs set purpose = 'backfill'",
    ],
)
def test_service_role_cannot_insert_definitions_or_mutate_observations(
    seeded_env: MetricEnv, statement: str
) -> None:
    _write_observation(seeded_env)
    with psycopg.connect(seeded_env.database_url) as conn, pytest.raises(
        errors.InsufficientPrivilege
    ), conn.transaction():
        conn.execute("set local role service_role")
        conn.execute(statement.encode("utf-8"))


def test_access_rls_and_schema_inventory(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as conn:
        with conn.transaction():
            rels = conn.execute(
                "select c.relname, c.relkind, c.relrowsecurity from pg_class as c "
                "join pg_namespace as n on n.oid = c.relnamespace "
                "where n.nspname = 'metrics' and c.relkind in ('r', 'p', 'v', 'm', 'f')"
            ).fetchall()
            assert {r[0] for r in rels} == METRICS_TABLES and len(rels) == 6
            assert all(r[1] == "r" and r[2] is True for r in rels)
            assert conn.execute(
                "select count(*) from pg_policies where schemaname = 'metrics'"
            ).fetchone() == (0,)
            funcs = conn.execute(
                "select p.proname, p.prosecdef from pg_proc as p "
                "join pg_namespace as n on n.oid = p.pronamespace where n.nspname = 'metrics'"
            ).fetchall()
            assert {f[0] for f in funcs} == METRICS_FUNCTIONS and len(funcs) == 6
            assert all(f[1] is False for f in funcs)
            roles, tables = ["anon", "authenticated", "public"], list(METRICS_TABLES)
            assert conn.execute(
                "select (select count(*) from unnest(%s::text[]) r(n), "
                "unnest(array['USAGE', 'CREATE']) p(v) "
                "where has_schema_privilege(r.n, 'metrics', p.v)), "
                "(select count(*) from unnest(%s::text[]) r(n), unnest(%s::text[]) t(name), "
                "unnest(array['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES',"
                "'TRIGGER']) p(v) where has_table_privilege(r.n, 'metrics.' || t.name, p.v)), "
                "(select count(*) from unnest(%s::text[]) r(n), unnest(%s::text[]) t(name), "
                "unnest(array['SELECT','INSERT','UPDATE','REFERENCES']) p(v) "
                "where has_any_column_privilege(r.n, 'metrics.' || t.name, p.v))",
                (roles, roles, tables, roles, tables),
            ).fetchone() == (0, 0, 0)
        for role in ("anon", "authenticated"):
            with pytest.raises(errors.InsufficientPrivilege), conn.transaction():
                conn.execute(sql.SQL("set local role {}").format(sql.Identifier(role)))
                conn.execute("select 1 from metrics.metric_observations")


def _add_mapping_version(env: MetricEnv, column: str, value: str) -> UUID:
    """Store the next version of the loans mapping with one column changed."""
    columns = [
        "concept_mapping_id", "canonical_concept_id", "reporting_scope_id",
        "canonical_concept_version_id", "definition_version", "valid_from", "valid_to",
        "transformation_key", "comparability", "lifecycle", "methodology_notes", "provenance",
        "definition_snapshot", "definition_hash", "git_sha",
    ]
    statement = sql.SQL(
        "insert into semantic.concept_mapping_versions ({}) select {} "
        "from semantic.concept_mapping_versions where concept_mapping_version_id = %s "
        "returning concept_mapping_version_id"
    ).format(
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(
            sql.SQL("definition_version + 1") if name == "definition_version"
            else sql.Literal(value) if name == column
            else sql.Identifier(name)
            for name in columns
        ),
    )
    with psycopg.connect(env.database_url) as conn:
        row = conn.execute(statement, (env.specs()[0].concept_mapping_version_id,)).fetchone()
    assert row is not None and isinstance(row[0], UUID)
    return row[0]


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("lifecycle", "draft"),
        ("comparability", "NOT_COMPARABLE"),
        ("transformation_key", "scale_by_thousand"),
        ("valid_to", "2026-05-31"),
    ],
)
def test_unusable_mapping_version_refused(seeded_env: MetricEnv, column: str, value: str) -> None:
    _, _, num, den = seeded_env.specs()
    unusable = replace(
        num, concept_mapping_version_id=_add_mapping_version(seeded_env, column, value)
    )
    with pytest.raises(errors.RaiseException, match="declared input contract"):
        _write_observation(seeded_env, inputs=(unusable, den))


def test_fact_of_another_concept_refused(seeded_env: MetricEnv) -> None:
    _, _, num, den = seeded_env.specs()
    with pytest.raises(errors.RaiseException, match="declared input contract"):
        _write_observation(
            seeded_env, inputs=(replace(num, reported_fact_id=den.reported_fact_id), den)
        )


def test_fact_and_mapping_of_another_scope_refused(seeded_env: MetricEnv) -> None:
    _, _, num, den = seeded_env.specs()
    sofom = seeded_env.scopes["bank_with_sofom_er"]
    with psycopg.connect(seeded_env.database_url) as conn, conn.transaction():
        conn.execute(
            "insert into semantic.canonical_concept_version_scopes "
            "select canonical_concept_version_id, %s from semantic.concept_mapping_versions "
            "where concept_mapping_version_id = %s on conflict do nothing",
            (sofom, num.concept_mapping_version_id),
        )
        mapping_version = _fetch_uuid(
            conn,
            "with source as (select v.*, m.regulatory_concept_id "
            "from semantic.concept_mapping_versions v join semantic.concept_mappings m "
            "using (concept_mapping_id) where v.concept_mapping_version_id = %s), "
            "mapping as (insert into semantic.concept_mappings (regulatory_concept_id, "
            "reporting_scope_id, canonical_concept_id) select regulatory_concept_id, %s, "
            "canonical_concept_id from source returning concept_mapping_id) "
            "insert into semantic.concept_mapping_versions (concept_mapping_id, "
            "canonical_concept_id, reporting_scope_id, canonical_concept_version_id, "
            "definition_version, valid_from, comparability, lifecycle, methodology_notes, "
            "provenance, definition_snapshot, definition_hash, git_sha) "
            "select mapping.concept_mapping_id, canonical_concept_id, %s, "
            "canonical_concept_version_id, 1, valid_from, comparability, lifecycle, "
            "methodology_notes, provenance, definition_snapshot, definition_hash, git_sha "
            "from source, mapping returning concept_mapping_version_id",
            (num.concept_mapping_version_id, sofom, sofom),
        )
        row = conn.execute(
            "select other.reported_fact_id from reported.reported_facts as fact "
            "join reported.reported_facts as other using (regulatory_registration_id, "
            "regulatory_concept_id, period_end) "
            "where fact.reported_fact_id = %s and other.reporting_scope_id = %s",
            (num.reported_fact_id, sofom),
        ).fetchone()
    assert row is not None and isinstance(row[0], int)
    other_scope = InputSpec("numerator", 1, row[0], mapping_version)
    with pytest.raises(errors.RaiseException, match="declared input contract"):
        _write_observation(seeded_env, inputs=(other_scope, den))


def test_period_must_be_a_month_end(seeded_env: MetricEnv) -> None:
    with psycopg.connect(seeded_env.database_url) as conn:
        run_id = _create_run(conn)
        with pytest.raises(errors.CheckViolation) as raised:
            conn.execute(
                "insert into metrics.metric_observations (metric_definition_version_id, "
                "reporting_scope_id, institution_id, period_end, metric_value, comparability, "
                "input_set_hash, calculation_run_id) "
                "values (%s, %s, %s, '2026-06-29', 1, 'EXACT', %s, %s)",
                (seeded_env.metric_version_id, seeded_env.scopes["individual_legal_entity"],
                 seeded_env.specs()[0].institution_id, DEF_HASH, run_id),
            )
    assert raised.value.diag.constraint_name == "metric_observations_period_is_month_end"


def test_runtime_role_has_exactly_the_documented_privileges(migrated_database_url: str) -> None:
    with psycopg.connect(migrated_database_url) as conn:
        whole_table = conn.execute(
            "select table_name, privilege_type from information_schema.table_privileges "
            "where table_schema = 'metrics' and grantee = 'service_role'"
        ).fetchall()
        columns = conn.execute(
            "select table_name, privilege_type, "
            "array_agg(column_name::text order by column_name::text) "
            "from information_schema.column_privileges where table_schema = 'metrics' "
            "and grantee = 'service_role' and privilege_type <> 'SELECT' group by 1, 2"
        ).fetchall()
    assert set(whole_table) == {(table, "SELECT") for table in METRICS_TABLES}
    assert {(table, kind): names for table, kind, names in columns} == {
        ("calculation_runs", "INSERT"): ["git_sha", "knowledge_cutoff", "parameters", "purpose"],
        ("calculation_runs", "UPDATE"): ["error_code", "error_summary", "status"],
        ("metric_observations", "INSERT"): [
            "calculation_run_id", "comparability", "input_set_hash", "institution_id",
            "metric_definition_version_id", "metric_value", "period_end",
            "predecessor_metric_observation_id", "reporting_scope_id",
        ],
        ("metric_observation_inputs", "INSERT"): [
            "concept_mapping_version_id", "input_ordinal", "input_role", "metric_observation_id",
            "reported_fact_id",
        ],
    }


def test_definition_inputs_are_complete_and_closed(seeded_env: MetricEnv) -> None:
    scope = seeded_env.scopes["individual_legal_entity"]
    message = "exactly its declared input_count"
    with psycopg.connect(seeded_env.database_url) as conn:
        with pytest.raises(errors.RaiseException, match=message), conn.transaction():
            conn.execute(
                "insert into metrics.metric_definition_version_inputs values "
                "(%s, 'late_role', %s, %s)",
                (seeded_env.metric_version_id, seeded_env.concepts["net_income_ytd"], scope),
            )
        with pytest.raises(errors.RaiseException, match=message), conn.transaction():
            _insert_version(
                conn, seeded_env.metric_definition_id, 2, scope, seeded_env.concepts,
                input_count=3,
            )


def test_run_cannot_finish_with_an_older_snapshot(seeded_env: MetricEnv) -> None:
    with psycopg.connect(seeded_env.database_url) as conn:
        with conn.transaction():
            run_id = _create_run(conn)
        conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        with pytest.raises(errors.RaiseException, match="read committed"), conn.transaction():
            _finish_run(conn, run_id, "failed")


def _insert_observation_row(
    database_url: str,
    *,
    version_id: UUID,
    scope_id: UUID,
    institution_id: UUID,
    period_end: date,
    inputs: Sequence[InputSpec],
) -> int:
    digest = _input_set_hash(inputs)
    with psycopg.connect(database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        run_id = _create_run(conn)
        row = conn.execute(
            "insert into metrics.metric_observations (metric_definition_version_id, "
            "reporting_scope_id, institution_id, period_end, metric_value, comparability, "
            "input_set_hash, calculation_run_id) "
            "values (%s, %s, %s, %s, 0.25, 'EXACT', %s, %s) returning metric_observation_id",
            (version_id, scope_id, institution_id, period_end, digest, run_id),
        ).fetchone()
        assert row is not None and isinstance(row[0], int)
        obs_id = row[0]
        for item in inputs:
            conn.execute(
                "insert into metrics.metric_observation_inputs (metric_observation_id, "
                "input_role, input_ordinal, reported_fact_id, concept_mapping_version_id) "
                "values (%s, %s, %s, %s, %s)",
                (obs_id, item.role, item.ordinal, item.reported_fact_id,
                 item.concept_mapping_version_id),
            )
        _finish_run(conn, run_id, "succeeded")
    return obs_id


def test_input_addressing_guard_fixed_institution_and_leap_year_offset(
    migrated_database_url: str,
    tmp_path: Path,
) -> None:
    bundle, source = _bundle_and_source()
    store = LocalArtifactStore(tmp_path)
    feb_periods = ("202302", "202402", "202502")
    csv = _synthetic_historical_csv(feb_periods, later_period="202503")
    with psycopg.connect(migrated_database_url) as conn:
        _publish(conn, bundle)
        run_backfill(
            conn,
            _build_outcome(
                source,
                historical_csv=csv,
                concept_csv=_synthetic_concept_catalog_csv(),
            ),
            store,
            source=source,
            git_sha=GIT_SHA,
            periods=feb_periods,
        )
        with conn.transaction():
            scopes = _id_map(
                conn, "select scope_code, reporting_scope_id from registry.reporting_scopes"
            )
            concepts = _id_map(
                conn, "select concept_code, canonical_concept_id from semantic.canonical_concepts"
            )
            share_version_id = _fetch_uuid(
                conn,
                "select v.metric_definition_version_id "
                "from metrics.metric_definition_versions v "
                "join metrics.metric_definitions d using (metric_definition_id) "
                "where d.metric_code = 'loans_market_share' and v.definition_version = 1",
            )
            yoy_def_id = _fetch_uuid(
                conn,
                "insert into metrics.metric_definitions (metric_code) "
                "values ('yoy_loans_test') returning metric_definition_id",
            )
            yoy_version_id = _fetch_uuid(
                conn,
                "insert into metrics.metric_definition_versions (metric_definition_id, "
                "definition_version, label, methodology_description, lifecycle, "
                "implementation_key, reporting_scope_rule, reporting_scope_id, frequency, "
                "output_unit_code, display_format, display_decimal_places, rounding_mode, "
                "calculation_decimal_places, input_count, definition_snapshot, "
                "definition_hash, git_sha) "
                "values (%s, 1, 'YoY loans', 'Compare with 12 months earlier.', 'active', "
                "'loans_to_deposits', 'exact', %s, 'monthly', 'ratio', 'percent', 2, "
                "'ROUND_HALF_EVEN', 18, 2, '{}'::jsonb, %s, %s) "
                "returning metric_definition_version_id",
                (yoy_def_id, scopes["individual_legal_entity"], DEF_HASH, GIT_SHA),
            )
            for role, offset in (("current", 0), ("prior", 12)):
                conn.execute(
                    "insert into metrics.metric_definition_version_inputs "
                    "(metric_definition_version_id, input_role, canonical_concept_id, "
                    "reporting_scope_id, institution_id, period_offset_months) "
                    "values (%s, %s, %s, %s, null, %s)",
                    (yoy_version_id, role, concepts["gross_loans"],
                     scopes["individual_legal_entity"], offset),
                )

    canonical = _load_canonical(migrated_database_url)
    scope_id = scopes["individual_legal_entity"]
    bbva_2023 = canonical[(INSTITUTION, "gross_loans", date(2023, 2, 28))]
    bbva_2024 = canonical[(INSTITUTION, "gross_loans", date(2024, 2, 29))]
    bbva_2025 = canonical[(INSTITUTION, "gross_loans", date(2025, 2, 28))]
    banorte_2025 = canonical[("banorte", "gross_loans", date(2025, 2, 28))]
    total_2024 = canonical[("banca_multiple_total", "gross_loans", date(2024, 2, 29))]
    total_2025 = canonical[("banca_multiple_total", "gross_loans", date(2025, 2, 28))]

    # Fixed-institution guard: refuses total of another month and another bank as denominator.
    with pytest.raises(errors.RaiseException, match="declared input contract"):
        _insert_observation_row(
            migrated_database_url,
            version_id=share_version_id,
            scope_id=scope_id,
            institution_id=bbva_2025.institution_id,
            period_end=date(2025, 2, 28),
            inputs=(
                InputSpec("numerator", 1, bbva_2025.reported_fact_id,
                          bbva_2025.concept_mapping_version_id),
                InputSpec("denominator", 1, total_2024.reported_fact_id,
                          total_2024.concept_mapping_version_id),
            ),
        )
    with pytest.raises(errors.RaiseException, match="declared input contract"):
        _insert_observation_row(
            migrated_database_url,
            version_id=share_version_id,
            scope_id=scope_id,
            institution_id=bbva_2025.institution_id,
            period_end=date(2025, 2, 28),
            inputs=(
                InputSpec("numerator", 1, bbva_2025.reported_fact_id,
                          bbva_2025.concept_mapping_version_id),
                InputSpec("denominator", 1, banorte_2025.reported_fact_id,
                          banorte_2025.concept_mapping_version_id),
            ),
        )
    _insert_observation_row(
        migrated_database_url,
        version_id=share_version_id,
        scope_id=scope_id,
        institution_id=bbva_2025.institution_id,
        period_end=date(2025, 2, 28),
        inputs=(
            InputSpec("numerator", 1, bbva_2025.reported_fact_id,
                      bbva_2025.concept_mapping_version_id),
            InputSpec("denominator", 1, total_2025.reported_fact_id,
                      total_2025.concept_mapping_version_id),
        ),
    )

    # 12-month offset guard: accepts leap-year Feb 29 -> Feb 28 and Feb 28 -> Feb 29.
    obs_leap = _insert_observation_row(
        migrated_database_url,
        version_id=yoy_version_id,
        scope_id=scope_id,
        institution_id=bbva_2024.institution_id,
        period_end=date(2024, 2, 29),
        inputs=(
            InputSpec("current", 1, bbva_2024.reported_fact_id,
                      bbva_2024.concept_mapping_version_id),
            InputSpec("prior", 1, bbva_2023.reported_fact_id,
                      bbva_2023.concept_mapping_version_id),
        ),
    )
    obs_after_leap = _insert_observation_row(
        migrated_database_url,
        version_id=yoy_version_id,
        scope_id=scope_id,
        institution_id=bbva_2025.institution_id,
        period_end=date(2025, 2, 28),
        inputs=(
            InputSpec("current", 1, bbva_2025.reported_fact_id,
                      bbva_2025.concept_mapping_version_id),
            InputSpec("prior", 1, bbva_2024.reported_fact_id,
                      bbva_2024.concept_mapping_version_id),
        ),
    )

    # Wrong offset (0 or 24 months instead of 12) is refused.
    for wrong_prior in (bbva_2024, bbva_2025):
        with pytest.raises(errors.RaiseException, match="declared input contract"):
            _insert_observation_row(
                migrated_database_url,
                version_id=yoy_version_id,
                scope_id=scope_id,
                institution_id=bbva_2024.institution_id,
                period_end=date(2024, 2, 29),
                inputs=(
                    InputSpec("current", 1, bbva_2024.reported_fact_id,
                              bbva_2024.concept_mapping_version_id),
                    InputSpec("prior", 1, wrong_prior.reported_fact_id,
                              wrong_prior.concept_mapping_version_id),
                ),
            )
    with pytest.raises(errors.RaiseException, match="declared input contract"):
        _insert_observation_row(
            migrated_database_url,
            version_id=yoy_version_id,
            scope_id=scope_id,
            institution_id=bbva_2025.institution_id,
            period_end=date(2025, 2, 28),
            inputs=(
                InputSpec("current", 1, bbva_2025.reported_fact_id,
                          bbva_2025.concept_mapping_version_id),
                InputSpec("prior", 1, bbva_2023.reported_fact_id,
                          bbva_2023.concept_mapping_version_id),
            ),
        )

    # Both YoY observations are current in serving.current_metric_observations_v2.
    with psycopg.connect(migrated_database_url) as conn, conn.transaction():
        conn.execute("set local role service_role")
        current_yoy = conn.execute(
            "select metric_observation_id from serving.current_metric_observations_v2 "
            "where metric_definition_version_id = %s order by period_end",
            (yoy_version_id,),
        ).fetchall()
    assert current_yoy == [(obs_leap,), (obs_after_leap,)]
