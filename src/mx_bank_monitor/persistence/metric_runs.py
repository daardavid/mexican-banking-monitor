"""Audited calculation runs that persist versioned metric observations (ADR 0013)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from uuid import UUID

import psycopg
from psycopg import pq

from mx_bank_monitor.config.models import MetricDefinition
from mx_bank_monitor.domain.metric_engine import (
    METRIC_IMPLEMENTATIONS,
    MetricImplementation,
    MetricUndefinedError,
    round_half_even,
)
from mx_bank_monitor.persistence.definitions import canonical_json, metric_definition_hash
from mx_bank_monitor.persistence.quality_issues import insert_issue
from mx_bank_monitor.persistence.regulatory_slice import AGGREGATE_REGISTRATION_TYPES

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

_WEAKEST_FIRST = ("PROXY", "HARMONIZED", "EXACT")
_VALUE_LIMIT = Decimal(10) ** 20  # The integer part of the stored numeric(38,18) domain.
_STABLE_READ_ATTEMPTS = 3
_GAP_CLOSED_POLICY_KEY = "metric_gap_closed"
_GAP_CLOSED_POLICY_VERSION = "1"
_GAP_CLOSED_REASON = "Metric calculation gap is no longer present."


class MetricRunError(RuntimeError):
    """A metric could not be calculated. Its message is safe for user-facing output."""

    def __init__(self, code: str, summary: str) -> None:
        self.code = code
        super().__init__(summary)


@dataclass(frozen=True, slots=True)
class SkippedMetric:
    institution_code: str
    period_end: date
    reason: str


@dataclass(frozen=True, slots=True)
class MetricRunReport:
    calculation_run_id: UUID
    status: str
    created: int
    reused: int
    skipped: tuple[SkippedMetric, ...]


@dataclass(frozen=True, slots=True)
class _Definition:
    metric_id: UUID
    version_id: UUID
    scope_id: UUID


@dataclass(frozen=True, slots=True)
class _Input:
    role: str
    institution_id: UUID
    institution_code: str
    period_end: date
    reported_fact_id: int
    mapping_version_id: UUID
    comparability: str
    value: Decimal


@dataclass(frozen=True, slots=True)
class _Observation:
    institution_id: UUID
    period_end: date
    value: Decimal
    inputs: tuple[_Input, ...]

    @property
    def comparability(self) -> str:
        return min((item.comparability for item in self.inputs), key=_WEAKEST_FIRST.index)

    @property
    def input_set_hash(self) -> str:
        lines = sorted(
            (item.role.encode(), f"{item.role}:1:{item.reported_fact_id}:{item.mapping_version_id}")
            for item in self.inputs
        )
        return sha256("\n".join(line for _, line in lines).encode()).hexdigest()


def calculate_metric(
    connection: DatabaseConnection,
    metric: MetricDefinition,
    *,
    git_sha: str,
    purpose: str = "manual",
) -> MetricRunReport:
    """Calculate one published metric for every institution and month with stored inputs.

    Inputs, run, observations, and final status belong to one transaction. A failure stores nothing
    except a ``failed`` run. A value that cannot be calculated is skipped and recorded in the run.
    """
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise MetricRunError(
            "database_failed", "the calculation needs a connection without an open transaction"
        )
    implementation = METRIC_IMPLEMENTATIONS.get(metric.implementation_key or "")
    if implementation is None:
        raise MetricRunError(
            "implementation_missing", f"metric {metric.code} has no registered implementation"
        )
    try:
        with connection.transaction():
            connection.execute("set transaction isolation level read committed")
            connection.execute("set local role service_role")
            connection.execute(
                "select pg_advisory_xact_lock_shared(hashtextextended('mbm.definitions', 0)), "
                "pg_advisory_xact_lock(hashtextextended(%s, 0))",
                (f"mbm.metric.{metric.code}",),
            )
            definition = _published_definition(connection, metric)
            inputs, expected, knowledge_cutoff = _load_stable_inputs(connection, definition)
            observations, skipped = _calculate(metric, implementation, inputs, expected)
            return _persist(
                connection,
                metric,
                definition,
                observations,
                skipped,
                knowledge_cutoff=knowledge_cutoff,
                git_sha=git_sha,
                purpose=purpose,
            )
    except MetricRunError as error:
        _record_failure(connection, metric, error, git_sha=git_sha, purpose=purpose)
        raise
    except psycopg.Error as error:
        failure = MetricRunError(
            "database_failed",
            f"database failure during calculation (SQLSTATE {error.sqlstate or 'none'})",
        )
        _record_failure(connection, metric, failure, git_sha=git_sha, purpose=purpose)
        raise failure from None


def _published_definition(connection: DatabaseConnection, metric: MetricDefinition) -> _Definition:
    row = connection.execute(
        "select v.definition_version, v.lifecycle, v.definition_hash, "
        "v.metric_definition_id, v.metric_definition_version_id, v.reporting_scope_id "
        "from metrics.metric_definitions d "
        "join metrics.metric_definition_versions v using (metric_definition_id) "
        "where d.metric_code = %s order by v.definition_version desc limit 1",
        (metric.code,),
    ).fetchone()
    expected = (metric.definition_version, "active", metric_definition_hash(metric))
    if row is None or row[:3] != expected:
        raise MetricRunError(
            "definition_mismatch",
            f"the active published definition of {metric.code} does not match the configuration",
        )
    metric_id, version_id, scope_id = row[3:]
    assert isinstance(metric_id, UUID)
    assert isinstance(version_id, UUID) and isinstance(scope_id, UUID)
    return _Definition(metric_id, version_id, scope_id)


def _database_clock(connection: DatabaseConnection) -> datetime:
    row = connection.execute("select clock_timestamp()").fetchone()
    assert row is not None and isinstance(row[0], datetime)
    return row[0]


def _load_stable_inputs(
    connection: DatabaseConnection, definition: _Definition
) -> tuple[list[_Input], list[tuple[str, date]], datetime]:
    """Read inputs, expected institution-periods, and a cutoff where they were stable.

    Reviews are not locked. Equal reads before and after the cutoff show that none changed the
    inputs around it.
    """
    snapshot = _load_snapshot(connection, definition)
    for _ in range(_STABLE_READ_ATTEMPTS):
        cutoff = _database_clock(connection)
        latest = _load_snapshot(connection, definition)
        if latest == snapshot:
            return snapshot[0], snapshot[1], cutoff
        snapshot = latest
    raise MetricRunError("inputs_unstable", "the inputs kept changing while they were read")


def _load_snapshot(
    connection: DatabaseConnection, definition: _Definition
) -> tuple[list[_Input], list[tuple[str, date]]]:
    expected_subjects = _load_expected_subjects(connection, definition)
    expected = [(code, period_end) for _, code, period_end in expected_subjects]
    if not expected_subjects:
        return [], expected
    return _load_inputs(connection, definition, expected_subjects), expected


def _load_expected_subjects(
    connection: DatabaseConnection, definition: _Definition
) -> list[tuple[UUID, str, date]]:
    # Only subject banks with offset-0 inputs, stored values, or open gaps open a month.
    # For metrics with offset inputs, months whose offset falls before the first available
    # month of that concept, scope, and institution address are not candidates.
    rows = connection.execute(
        "with offset_floor as ("
        "select declared.input_role, declared.period_offset_months, "
        "min(o.period_end) as first_period_end "
        "from metrics.metric_definition_version_inputs declared "
        "left join semantic.canonical_observations_v2 o "
        "on o.canonical_concept_id = declared.canonical_concept_id "
        "and o.reporting_scope_id = declared.reporting_scope_id "
        "and ("
        "(declared.institution_id is not null and o.institution_id = declared.institution_id) "
        "or ("
        "declared.institution_id is null "
        "and exists ("
        "select 1 from registry.regulatory_registrations reg "
        "where reg.institution_id = o.institution_id "
        "and reg.registration_type <> all(%(aggregate_types)s::text[]) "
        "and reg.validity @> o.period_end"
        ") "
        "and not exists ("
        "select 1 from registry.regulatory_registrations agg "
        "where agg.institution_id = o.institution_id "
        "and agg.registration_type = any(%(aggregate_types)s::text[]) "
        "and agg.validity @> o.period_end"
        ")"
        ")"
        ") "
        "where declared.metric_definition_version_id = %(version)s "
        "and declared.period_offset_months > 0 "
        "group by declared.input_role, declared.period_offset_months"
        "), candidate_period as ("
        "select distinct o.period_end "
        "from metrics.metric_definition_version_inputs declared "
        "join semantic.canonical_observations_v2 o "
        "on o.canonical_concept_id = declared.canonical_concept_id "
        "and o.reporting_scope_id = declared.reporting_scope_id "
        "join registry.regulatory_registrations reg "
        "on reg.institution_id = o.institution_id "
        "and reg.registration_type <> all(%(aggregate_types)s::text[]) "
        "and reg.validity @> o.period_end "
        "where declared.metric_definition_version_id = %(version)s "
        "and declared.institution_id is null "
        "and declared.period_offset_months = 0 "
        "and not exists ("
        "select 1 from registry.regulatory_registrations agg "
        "where agg.institution_id = o.institution_id "
        "and agg.registration_type = any(%(aggregate_types)s::text[]) "
        "and agg.validity @> o.period_end"
        ")"
        "), period as ("
        "select candidate.period_end from candidate_period candidate "
        "where not exists ("
        "select 1 from offset_floor floor_row "
        "where floor_row.first_period_end is null "
        "or ("
        "(candidate.period_end + 1) "
        "- pg_catalog.make_interval(months => floor_row.period_offset_months)"
        ")::date - 1 < floor_row.first_period_end"
        ") "
        "union select o.period_end from metrics.metric_observations o "
        "join metrics.metric_definition_versions v using (metric_definition_version_id) "
        "where v.metric_definition_id = %(metric)s "
        "union select (issue.details ->> 'period_end')::date from audit.open_quality_issues issue "
        "join metrics.metric_definitions d on d.metric_code = issue.details ->> 'metric_code' "
        "where issue.calculation_run_id is not null and issue.severity = 'WARNING' "
        "and d.metric_definition_id = %(metric)s"
        ") select distinct i.institution_id, i.institution_code, period.period_end from period "
        "join registry.regulatory_registrations as reg "
        "on reg.registration_type <> all(%(aggregate_types)s::text[]) "
        "and reg.validity @> period.period_end "
        "join registry.institutions as i on i.institution_id = reg.institution_id "
        "where not exists ("
        "select 1 from registry.regulatory_registrations as agg "
        "where agg.institution_id = reg.institution_id "
        "and agg.registration_type = any(%(aggregate_types)s::text[]) "
        "and agg.validity @> period.period_end"
        ") "
        "order by i.institution_code, period.period_end",
        {
            "aggregate_types": list(AGGREGATE_REGISTRATION_TYPES),
            "version": definition.version_id,
            "metric": definition.metric_id,
        },
    ).fetchall()
    expected: list[tuple[UUID, str, date]] = []
    for institution_id, code, period_end in rows:
        assert isinstance(institution_id, UUID) and isinstance(code, str)
        assert type(period_end) is date
        expected.append((institution_id, code, period_end))
    return expected


def _load_inputs(
    connection: DatabaseConnection,
    definition: _Definition,
    expected_subjects: Sequence[tuple[UUID, str, date]],
) -> list[_Input]:
    """Read the observations of the declared concepts once and match them to each subject here.

    One SQL join of subjects, declared inputs, and observations stalls: with many declared inputs
    the planner expects one observation and scans everything for each subject.
    """
    declared = connection.execute(
        "select input_role, canonical_concept_id, reporting_scope_id, institution_id, "
        "period_offset_months from metrics.metric_definition_version_inputs "
        "where metric_definition_version_id = %s order by input_role",
        (definition.version_id,),
    ).fetchall()
    observed: dict[tuple[object, ...], list[tuple[object, ...]]] = {}
    for row in connection.execute(
        "select canonical_concept_id, reporting_scope_id, institution_id, period_end, "
        "reported_fact_id, concept_mapping_version_id, comparability, canonical_value "
        "from semantic.canonical_observations_v2 where canonical_concept_id = any(%s) "
        "order by reported_fact_id",
        (list({item[1] for item in declared}),),
    ):
        observed.setdefault(row[:4], []).append(row[4:])
    return [
        _Input(role, institution_id, institution_code, period_end, *found)  # type: ignore[arg-type]
        for institution_id, institution_code, period_end in expected_subjects
        for role, concept_id, scope_id, fixed_institution_id, offset in declared
        for found in observed.get(
            (
                concept_id,
                scope_id,
                fixed_institution_id or institution_id,
                _months_before(period_end, offset),  # type: ignore[arg-type]
            ),
            (),
        )
    ]


def _months_before(period_end: date, months: int) -> date:
    """Return the month end that lies the given number of months before a month end."""
    index = period_end.year * 12 + period_end.month - months  # The month after the result.
    return date(index // 12, index % 12 + 1, 1) - timedelta(days=1)


def _calculate(
    metric: MetricDefinition,
    implementation: MetricImplementation,
    inputs: Sequence[_Input],
    expected: Sequence[tuple[str, date]],
) -> tuple[list[_Observation], list[SkippedMetric]]:
    groups: dict[tuple[str, date], list[_Input]] = {}
    for item in inputs:
        groups.setdefault((item.institution_code, item.period_end), []).append(item)
    for key in expected:
        groups.setdefault(key, [])
    declared = {item.role for item in metric.inputs}
    observations: list[_Observation] = []
    skipped: list[SkippedMetric] = []
    for (institution_code, period_end), group in sorted(groups.items()):
        try:
            if {item.role for item in group} != declared:
                raise MetricUndefinedError("missing_input")
            if len(group) != len(declared):
                raise MetricUndefinedError("ambiguous_input")
            exact = implementation.value(
                {item.role: item.value for item in group}, period_end.month
            )
            value = round_half_even(exact, metric.rounding.calculation_decimal_places)
            if abs(value) >= _VALUE_LIMIT:
                raise MetricUndefinedError("value_out_of_range")
        except MetricUndefinedError as error:
            skipped.append(SkippedMetric(institution_code, period_end, error.reason))
            continue
        observations.append(
            _Observation(
                institution_id=group[0].institution_id,
                period_end=period_end,
                value=value,
                inputs=tuple(group),
            )
        )
    return observations, skipped


def _start_run(
    connection: DatabaseConnection,
    parameters: dict[str, object],
    *,
    knowledge_cutoff: datetime,
    git_sha: str,
    purpose: str,
) -> UUID:
    row = connection.execute(
        "insert into metrics.calculation_runs (purpose, parameters, knowledge_cutoff, git_sha) "
        "values (%s, %s::jsonb, %s, %s) returning calculation_run_id",
        (purpose, canonical_json(parameters), knowledge_cutoff, git_sha),
    ).fetchone()
    assert row is not None and isinstance(row[0], UUID)
    connection.execute(
        "update metrics.calculation_runs set status = 'running' where calculation_run_id = %s",
        row,
    )
    return row[0]


def _persist(
    connection: DatabaseConnection,
    metric: MetricDefinition,
    definition: _Definition,
    observations: Sequence[_Observation],
    skipped: Sequence[SkippedMetric],
    *,
    knowledge_cutoff: datetime,
    git_sha: str,
    purpose: str,
) -> MetricRunReport:
    parameters: dict[str, object] = {
        "metric_code": metric.code,
        "definition_version": metric.definition_version,
        "skipped": [
            {
                "institution_code": item.institution_code,
                "period_end": item.period_end.isoformat(),
                "reason": item.reason,
            }
            for item in skipped
        ],
    }
    run_id = _start_run(
        connection,
        parameters,
        knowledge_cutoff=knowledge_cutoff,
        git_sha=git_sha,
        purpose=purpose,
    )
    created = sum(_insert(connection, definition, run_id, item) for item in observations)
    _sync_quality_issues(connection, metric, run_id, skipped, git_sha=git_sha)
    status = "succeeded" if created else "no_change"
    connection.execute(
        "update metrics.calculation_runs set status = %s where calculation_run_id = %s",
        (status, run_id),
    )
    return MetricRunReport(
        calculation_run_id=run_id,
        status=status,
        created=created,
        reused=len(observations) - created,
        skipped=tuple(skipped),
    )


def _sync_quality_issues(
    connection: DatabaseConnection,
    metric: MetricDefinition,
    run_id: UUID,
    skipped: Sequence[SkippedMetric],
    *,
    git_sha: str,
) -> None:
    open_rows = connection.execute(
        "select quality_issue_id, issue_code, details "
        "from audit.open_quality_issues "
        "where severity = 'WARNING' "
        "and calculation_run_id is not null "
        "and details ->> 'metric_code' = %s",
        (metric.code,),
    ).fetchall()

    desired: dict[tuple[str, str], dict[str, object]] = {}
    for item in skipped:
        details: dict[str, object] = {
            "metric_code": metric.code,
            "institution_code": item.institution_code,
            "period_end": item.period_end.isoformat(),
        }
        desired[(item.reason, canonical_json(details))] = details

    open_keys: set[tuple[str, str]] = set()
    for issue_id, issue_code, raw_details in open_rows:
        assert (
            type(issue_id) is int
            and isinstance(issue_code, str)
            and isinstance(raw_details, dict)
        )
        key = (issue_code, canonical_json(raw_details))
        if key in desired:
            open_keys.add(key)
        else:
            connection.execute(
                "insert into audit.quality_issue_resolutions ("
                "quality_issue_id, actor_kind, human_actor_key, policy_implementation_key, "
                "policy_implementation_version, policy_git_sha, reason, review_decision_id"
                ") values (%s, 'SYSTEM_POLICY', null, %s, %s, %s, %s, null) "
                # A person may resolve the same warning meanwhile.
                "on conflict (quality_issue_id) do nothing",
                (
                    issue_id,
                    _GAP_CLOSED_POLICY_KEY,
                    _GAP_CLOSED_POLICY_VERSION,
                    git_sha,
                    _GAP_CLOSED_REASON,
                ),
            )

    for key, details in desired.items():
        if key not in open_keys:
            insert_issue(
                connection,
                code=key[0],
                severity="WARNING",
                details=details,
                calculation_run_id=run_id,
            )


def _insert(
    connection: DatabaseConnection,
    definition: _Definition,
    run_id: UUID,
    observation: _Observation,
) -> bool:
    """Insert one observation, or return ``False`` when the same inputs are already stored."""
    stored = connection.execute(
        "select metric_observation_id, input_set_hash, metric_value "
        "from metrics.metric_observations where metric_definition_version_id = %s "
        "and institution_id = %s and period_end = %s order by metric_observation_id",
        (definition.version_id, observation.institution_id, observation.period_end),
    ).fetchall()
    for _, input_set_hash, value in stored:
        if input_set_hash == observation.input_set_hash:
            if value != observation.value:
                raise MetricRunError(
                    "determinism_violation",
                    "the same definition version and inputs produced a different value",
                )
            return False
    row = connection.execute(
        "insert into metrics.metric_observations (metric_definition_version_id, "
        "reporting_scope_id, institution_id, period_end, metric_value, comparability, "
        "input_set_hash, calculation_run_id, predecessor_metric_observation_id) "
        "values (%s, %s, %s, %s, %s, %s, %s, %s, %s) returning metric_observation_id",
        (
            definition.version_id,
            definition.scope_id,
            observation.institution_id,
            observation.period_end,
            observation.value,
            observation.comparability,
            observation.input_set_hash,
            run_id,
            stored[-1][0] if stored else None,
        ),
    ).fetchone()
    assert row is not None
    for item in observation.inputs:
        connection.execute(
            "insert into metrics.metric_observation_inputs "
            "(metric_observation_id, input_role, reported_fact_id, concept_mapping_version_id) "
            "values (%s, %s, %s, %s)",
            (row[0], item.role, item.reported_fact_id, item.mapping_version_id),
        )
    return True


def _record_failure(
    connection: DatabaseConnection,
    metric: MetricDefinition,
    failure: MetricRunError,
    *,
    git_sha: str,
    purpose: str,
) -> None:
    parameters: dict[str, object] = {
        "metric_code": metric.code,
        "definition_version": metric.definition_version,
    }
    try:
        with connection.transaction():
            connection.execute("set local role service_role")
            run_id = _start_run(
                connection,
                parameters,
                knowledge_cutoff=_database_clock(connection),
                git_sha=git_sha,
                purpose=purpose,
            )
            connection.execute(
                "update metrics.calculation_runs set status = 'failed', "
                "error_code = %s, error_summary = %s where calculation_run_id = %s",
                (failure.code, str(failure), run_id),
            )
    except psycopg.Error:
        # The caller still raises the original failure; an unreachable database has no audit.
        return
