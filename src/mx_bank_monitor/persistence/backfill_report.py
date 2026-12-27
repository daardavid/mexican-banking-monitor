"""Read-only backfill quality report deciding whether a CNBV window may be extended."""

from __future__ import annotations

import calendar
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from itertools import pairwise
from typing import Final, Literal
from uuid import UUID

import psycopg
from psycopg import pq

from mx_bank_monitor.ingestion.cnbv_historical_series import SourcePeriod
from mx_bank_monitor.ingestion.cnbv_period_window import (
    WINDOW_CONCEPTS,
    WINDOW_INSTITUTIONS,
    WINDOW_SECTOR,
    MissingCombination,
    canonical_rows_sha256,
    canonical_value_text,
    expected_combinations,
    validate_periods,
)
from mx_bank_monitor.ingestion.discovery import is_audit_error_code, sanitize_summary
from mx_bank_monitor.persistence.regulatory_slice import (
    REGISTRATION_TYPES,
    SCOPE_BY_SALDO,
    UNIT_CODE,
)

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]
type MonthStatus = Literal["ready", "blocked"]
type HashStatus = Literal["match", "text_differs", "mismatch", "not_available"]
type WarningCode = Literal["large_change", "ytd_not_restarted"]

_SUPPORTED_SOURCE: Final = "cnbv_portfolio"
_COMPLETED_STATUSES: Final[frozenset[str]] = frozenset({"succeeded", "no_change"})
_FINISHED_STATUSES: Final[frozenset[str]] = _COMPLETED_STATUSES | {"failed"}
_SALDO_BY_SCOPE: Final[dict[str, str]] = {
    scope_code: saldo for saldo, scope_code in SCOPE_BY_SALDO.items()
}
_GOOD_HASH_STATES: Final[frozenset[HashStatus]] = frozenset({"match", "text_differs"})
_HUNDRED: Final = Decimal(100)
_LARGE_CHANGE_PERCENT: Final = Decimal(25)


class BackfillReportError(RuntimeError):
    """Auditable backfill report error carrying a safe error code and summary."""

    def __init__(self, code: str, summary: str) -> None:
        if not is_audit_error_code(code):
            raise ValueError(f"invalid audit error code: {code!r}")
        cleaned = sanitize_summary(summary) or "Backfill quality report failed."
        self.code = code
        self.summary = cleaned
        super().__init__(cleaned)


@dataclass(frozen=True, slots=True)
class MonthRunSummary:
    ingestion_run_id: UUID
    status: str
    row_count: int | None
    rows_sha256: str | None
    error_code: str | None
    values_sha256: str | None = None
    unregistered: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MonthQualityIssue:
    quality_issue_id: int
    severity: str
    code: str
    reported_fact_id: int | None
    ingestion_run_id: UUID | None


@dataclass(frozen=True, slots=True)
class MonthQualityReport:
    period: str
    status: MonthStatus
    reasons: tuple[str, ...]
    latest_run: MonthRunSummary | None
    latest_completed_run: MonthRunSummary | None
    expected_count: int
    observed_count: int
    publishable_count: int
    pending_count: int
    missing_combinations: tuple[MissingCombination, ...]
    hash_state: HashStatus
    rebuilt_rows_sha256: str | None
    open_issues: tuple[MonthQualityIssue, ...]
    notes: tuple[str, ...] = ()

    @property
    def open_issue_count(self) -> int:
        return len(self.open_issues)

    @property
    def ready(self) -> bool:
        return self.status == "ready"


@dataclass(frozen=True, slots=True)
class BackfillWarning:
    code: WarningCode
    institution_code: str
    concept_code: str
    scope_code: str
    previous_period: str
    current_period: str
    previous_value: Decimal
    current_value: Decimal


@dataclass(frozen=True, slots=True)
class BackfillQualityReport:
    source_code: str
    periods: tuple[MonthQualityReport, ...]
    warnings: tuple[BackfillWarning, ...]

    @property
    def ready(self) -> bool:
        return bool(self.periods) and all(item.status == "ready" for item in self.periods)


@dataclass(frozen=True, slots=True)
class _ObservedFact:
    reported_fact_id: int
    period: str
    period_kind: str
    institution_code: str
    entidad: str
    idconcepto: str
    scope_code: str
    saldo: str
    raw_value: str
    parsed_value: Decimal


def _require_idle_connection(connection: DatabaseConnection) -> None:
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise BackfillReportError(
            "database_failed",
            "Connection must not have an open transaction.",
        )


def _database_summary(message: str, error: psycopg.Error) -> str:
    """Describe a driver error by SQLSTATE only: its text can quote row values."""
    return f"{message} (SQLSTATE {error.sqlstate or 'none'})."


def _as_uuid(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    raise BackfillReportError("database_failed", "Unexpected database identifier type.")


def _as_optional_uuid(value: object) -> UUID | None:
    return None if value is None else _as_uuid(value)


def _as_str(value: object) -> str:
    if isinstance(value, str):
        return value
    raise BackfillReportError("database_failed", "Unexpected database text type.")


def _as_optional_str(value: object) -> str | None:
    return None if value is None else _as_str(value)


def _as_int(value: object) -> int:
    if type(value) is int:
        return value
    raise BackfillReportError("database_failed", "Unexpected database integer type.")


def _as_optional_int(value: object) -> int | None:
    return None if value is None else _as_int(value)


def _as_date(value: object) -> date:
    if type(value) is date:
        return value
    raise BackfillReportError("database_failed", "Unexpected database date type.")


def _as_optional_date(value: object) -> date | None:
    return None if value is None else _as_date(value)


def _as_decimal(value: object) -> Decimal:
    if isinstance(value, Decimal):
        return value
    raise BackfillReportError("database_failed", "Unexpected database numeric type.")


def _as_json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    raise BackfillReportError("database_failed", "Unexpected database JSON object type.")


def _month_end(period: SourcePeriod) -> date:
    last_day = calendar.monthrange(period.year, period.month)[1]
    return date(period.year, period.month, last_day)


def _load_source_id(connection: DatabaseConnection, source_code: str) -> UUID:
    row = connection.execute(
        """
        select source_id
        from evidence.sources
        where source_code = %s
        """,
        (source_code,),
    ).fetchone()
    if row is None:
        raise BackfillReportError(
            "definitions_missing",
            "Published source definition was not found.",
        )
    return _as_uuid(row[0])


def _load_month_runs(
    connection: DatabaseConnection,
    *,
    source_id: UUID,
    period_codes: Sequence[str],
) -> tuple[dict[str, list[MonthRunSummary]], dict[UUID, str]]:
    rows = connection.execute(
        """
        select
            parameters ->> 'period',
            ingestion_run_id,
            status,
            parameters,
            error_code
        from audit.ingestion_runs
        where source_id = %s
          and parameters ->> 'kind' = 'backfill_period'
          and parameters ->> 'period' = any(%s::text[])
        order by
            coalesce(completed_at, started_at, created_at) desc,
            created_at desc,
            ingestion_run_id desc
        """,
        (source_id, list(period_codes)),
    ).fetchall()

    runs_by_period: dict[str, list[MonthRunSummary]] = {code: [] for code in period_codes}
    period_by_run_id: dict[UUID, str] = {}
    for row in rows:
        period = _as_str(row[0])
        run_id = _as_uuid(row[1])
        params = _as_json_object(row[3])
        raw_count = params.get("row_count")
        raw_sha = params.get("rows_sha256")
        raw_values_sha = params.get("values_sha256")
        raw_unregistered = params.get("unregistered_institutions")
        summary = MonthRunSummary(
            ingestion_run_id=run_id,
            status=_as_str(row[2]),
            row_count=raw_count if type(raw_count) is int else None,
            rows_sha256=raw_sha if isinstance(raw_sha, str) and raw_sha else None,
            error_code=_as_optional_str(row[4]),
            values_sha256=(
                raw_values_sha if isinstance(raw_values_sha, str) and raw_values_sha else None
            ),
            unregistered=(
                tuple(str(code) for code in raw_unregistered)
                if isinstance(raw_unregistered, list)
                else ()
            ),
        )
        runs_by_period[period].append(summary)
        period_by_run_id[run_id] = period
    return runs_by_period, period_by_run_id


def _load_latest_window_status(
    connection: DatabaseConnection,
    *,
    source_id: UUID,
    period_codes: Sequence[str],
) -> dict[str, str]:
    """Return the status of the newest load that covered each month, if there was one."""
    rows = connection.execute(
        """
        select distinct on (month.period)
            month.period,
            run.status
        from unnest(%s::text[]) as month(period)
        join audit.ingestion_runs as run
          on run.source_id = %s
         and run.parameters ->> 'kind' = 'backfill_window'
         and month.period
             between run.parameters ->> 'first_period' and run.parameters ->> 'last_period'
        order by
            month.period,
            coalesce(run.completed_at, run.started_at, run.created_at) desc,
            run.created_at desc,
            run.ingestion_run_id desc
        """,
        (list(period_codes), source_id),
    ).fetchall()
    return {_as_str(row[0]): _as_str(row[1]) for row in rows}


def _load_observed_facts(
    connection: DatabaseConnection,
    *,
    source_id: UUID,
    period_code_by_end: dict[date, str],
) -> dict[str, list[_ObservedFact]]:
    rows = connection.execute(
        """
        -- Read the view once. Joined directly, PostgreSQL can rebuild its recursive ancestry
        -- for every row, and the report does not finish with all the banks.
        with fact as materialized (
            select *
            from serving.current_observed_facts
            where source_id = %s
              and period_end = any(%s::date[])
              and unit_code = %s
              and dimensions = '{}'::jsonb
        )
        select
            fact.reported_fact_id,
            fact.period_end,
            fact.period_kind,
            inst.institution_code,
            reg.registration_code,
            rc.external_code,
            rs.scope_code,
            fact.raw_value,
            fact.parsed_value
        from fact
        join registry.regulatory_registrations as reg
          on reg.regulatory_registration_id = fact.regulatory_registration_id
        join registry.institutions as inst
          on inst.institution_id = reg.institution_id
        join registry.regulatory_concepts as rc
          on rc.regulatory_concept_id = fact.regulatory_concept_id
        join registry.reporting_scopes as rs
          on rs.reporting_scope_id = fact.reporting_scope_id
        where reg.registration_type = any(%s::text[])
          and reg.registration_code = any(%s::text[])
          and rc.external_code = any(%s::text[])
          and rs.scope_code = any(%s::text[])
        order by
            fact.period_end,
            reg.registration_code,
            rc.external_code,
            rs.scope_code,
            fact.reported_fact_id
        """,
        (
            source_id,
            list(period_code_by_end),
            UNIT_CODE,
            list(REGISTRATION_TYPES),
            list(WINDOW_INSTITUTIONS),
            list(WINDOW_CONCEPTS),
            list(_SALDO_BY_SCOPE),
        ),
    ).fetchall()

    facts_by_period: dict[str, list[_ObservedFact]] = {
        code: [] for code in period_code_by_end.values()
    }
    for row in rows:
        period = period_code_by_end[_as_date(row[1])]
        scope_code = _as_str(row[6])
        facts_by_period[period].append(
            _ObservedFact(
                reported_fact_id=_as_int(row[0]),
                period=period,
                period_kind=_as_str(row[2]),
                institution_code=_as_str(row[3]),
                entidad=_as_str(row[4]),
                idconcepto=_as_str(row[5]),
                scope_code=scope_code,
                saldo=_SALDO_BY_SCOPE[scope_code],
                raw_value=_as_str(row[7]),
                parsed_value=_as_decimal(row[8]),
            )
        )
    return facts_by_period


def _load_publishable_fact_ids(
    connection: DatabaseConnection,
    *,
    source_id: UUID,
    period_code_by_end: dict[date, str],
) -> dict[str, set[int]]:
    rows = connection.execute(
        """
        select
            fact.reported_fact_id,
            fact.period_end
        from serving.current_publishable_facts_v2 as fact
        join registry.regulatory_registrations as reg
          on reg.regulatory_registration_id = fact.regulatory_registration_id
        join registry.regulatory_concepts as rc
          on rc.regulatory_concept_id = fact.regulatory_concept_id
        join registry.reporting_scopes as rs
          on rs.reporting_scope_id = fact.reporting_scope_id
        where fact.source_id = %s
          and fact.period_end = any(%s::date[])
          and fact.unit_code = %s
          and fact.dimensions = '{}'::jsonb
          and reg.registration_type = any(%s::text[])
          and reg.registration_code = any(%s::text[])
          and rc.external_code = any(%s::text[])
          and rs.scope_code = any(%s::text[])
        """,
        (
            source_id,
            list(period_code_by_end),
            UNIT_CODE,
            list(REGISTRATION_TYPES),
            list(WINDOW_INSTITUTIONS),
            list(WINDOW_CONCEPTS),
            list(_SALDO_BY_SCOPE),
        ),
    ).fetchall()

    ids_by_period: dict[str, set[int]] = {code: set() for code in period_code_by_end.values()}
    for row in rows:
        period = period_code_by_end[_as_date(row[1])]
        ids_by_period[period].add(_as_int(row[0]))
    return ids_by_period


def _load_open_issues(
    connection: DatabaseConnection,
    *,
    source_id: UUID,
    period_code_by_end: dict[date, str],
    period_by_run_id: dict[UUID, str],
) -> dict[str, tuple[MonthQualityIssue, ...]]:
    rows = connection.execute(
        """
        select
            issue.quality_issue_id,
            issue.severity,
            issue.issue_code,
            issue.reported_fact_id,
            issue.ingestion_run_id,
            fact.period_end
        from audit.open_quality_issues as issue
        left join reported.reported_facts as fact
          on fact.reported_fact_id = issue.reported_fact_id
         and fact.source_id = %s
         and fact.period_end = any(%s::date[])
        where issue.severity in ('BLOCKER', 'REVIEW')
          and (
              issue.ingestion_run_id = any(%s::uuid[])
              or fact.reported_fact_id is not null
          )
        order by
            case issue.severity
                when 'BLOCKER' then 0
                else 1
            end,
            issue.quality_issue_id
        """,
        (source_id, list(period_code_by_end), list(period_by_run_id)),
    ).fetchall()

    collected: dict[str, list[MonthQualityIssue]] = {
        code: [] for code in period_code_by_end.values()
    }
    for row in rows:
        issue = MonthQualityIssue(
            quality_issue_id=_as_int(row[0]),
            severity=_as_str(row[1]),
            code=_as_str(row[2]),
            reported_fact_id=_as_optional_int(row[3]),
            ingestion_run_id=_as_optional_uuid(row[4]),
        )
        fact_period_end = _as_optional_date(row[5])
        matched_periods: set[str] = set()
        if issue.ingestion_run_id is not None and issue.ingestion_run_id in period_by_run_id:
            matched_periods.add(period_by_run_id[issue.ingestion_run_id])
        if fact_period_end is not None:
            matched_periods.add(period_code_by_end[fact_period_end])
        for period in matched_periods:
            collected[period].append(issue)

    return {period: tuple(items) for period, items in collected.items()}


def _build_month_report(
    *,
    period: str,
    runs: Sequence[MonthRunSummary],
    observed_facts: Sequence[_ObservedFact],
    publishable_ids: set[int],
    open_issues: tuple[MonthQualityIssue, ...],
    latest_window_status: str | None,
) -> MonthQualityReport:
    latest_run = runs[0] if runs else None
    latest_finished_run = next(
        (item for item in runs if item.status in _FINISHED_STATUSES),
        None,
    )
    latest_completed_run = next(
        (item for item in runs if item.status in _COMPLETED_STATUSES),
        None,
    )
    present = {(fact.entidad, fact.idconcepto, fact.saldo) for fact in observed_facts}
    expected = expected_combinations(period)
    missing = tuple(combo for combo in expected if combo not in present)
    pending_count = sum(
        1 for fact in observed_facts if fact.reported_fact_id not in publishable_ids
    )

    rebuilt_sha256: str | None = None
    rebuilt_values_sha256: str | None = None
    if not missing:
        rebuilt_sha256 = canonical_rows_sha256(
            (
                WINDOW_SECTOR,
                fact.idconcepto,
                fact.entidad,
                period,
                fact.saldo,
                fact.raw_value,
            )
            for fact in observed_facts
        )
        rebuilt_values_sha256 = canonical_rows_sha256(
            (
                WINDOW_SECTOR,
                fact.idconcepto,
                fact.entidad,
                period,
                fact.saldo,
                canonical_value_text(fact.parsed_value),
            )
            for fact in observed_facts
        )

    hash_state: HashStatus
    if (
        latest_completed_run is None
        or latest_completed_run.rows_sha256 is None
        or rebuilt_sha256 is None
    ):
        hash_state = "not_available"
    elif rebuilt_sha256 == latest_completed_run.rows_sha256:
        hash_state = "match"
    elif rebuilt_values_sha256 == latest_completed_run.values_sha256:
        hash_state = "text_differs"
    else:
        hash_state = "mismatch"

    reasons: list[str] = []
    if latest_completed_run is None:
        reasons.append("no_completed_run")
    if latest_finished_run is not None and latest_finished_run.status == "failed":
        reasons.append("latest_run_failed")
    if latest_window_status == "failed":
        reasons.append("latest_load_failed")
    if missing:
        reasons.append("missing_values")
    if pending_count > 0:
        reasons.append("pending_review")
    if latest_completed_run is not None and not missing and hash_state not in _GOOD_HASH_STATES:
        reasons.append("hash_mismatch")
    if open_issues:
        reasons.append("open_issues")

    notes: list[str] = []
    if (latest_run is not None and latest_run.status not in _FINISHED_STATUSES) or (
        latest_window_status is not None and latest_window_status not in _FINISHED_STATUSES
    ):
        notes.append("unfinished_run")
    if hash_state == "text_differs":
        notes.append("text_differs")
    if latest_finished_run is not None:
        notes.extend(f"unregistered_{code}" for code in latest_finished_run.unregistered)

    sorted_reasons = tuple(sorted(reasons))
    status: MonthStatus = "ready" if not sorted_reasons else "blocked"
    return MonthQualityReport(
        period=period,
        status=status,
        reasons=sorted_reasons,
        latest_run=latest_run,
        latest_completed_run=latest_completed_run,
        expected_count=len(expected),
        observed_count=len(observed_facts),
        publishable_count=len(publishable_ids),
        pending_count=pending_count,
        missing_combinations=missing,
        hash_state=hash_state,
        rebuilt_rows_sha256=rebuilt_sha256,
        open_issues=open_issues,
        notes=tuple(notes),
    )


def _is_large_change(old: Decimal, new: Decimal) -> bool:
    if old == 0:
        return new != 0
    return abs(new - old) * _HUNDRED >= _LARGE_CHANGE_PERCENT * abs(old)


def _is_ytd_not_restarted(december_value: Decimal, january_value: Decimal) -> bool:
    if december_value == 0 or january_value == 0:
        return False
    return abs(january_value) >= abs(december_value)


def _index_unique_facts(
    parsed_periods: Sequence[SourcePeriod],
    facts_by_period: dict[str, list[_ObservedFact]],
) -> dict[str, dict[tuple[str, str, str, str], Decimal]]:
    indexed: dict[str, dict[tuple[str, str, str, str], Decimal]] = {}
    for period_obj in parsed_periods:
        counts: dict[tuple[str, str, str, str], int] = {}
        values: dict[tuple[str, str, str, str], Decimal] = {}
        for fact in facts_by_period.get(period_obj.raw, ()):
            key = (fact.institution_code, fact.idconcepto, fact.scope_code, fact.period_kind)
            counts[key] = counts.get(key, 0) + 1
            values[key] = fact.parsed_value
        indexed[period_obj.raw] = {key: val for key, val in values.items() if counts[key] == 1}
    return indexed


def _collect_warnings(
    parsed_periods: Sequence[SourcePeriod],
    facts_by_period: dict[str, list[_ObservedFact]],
) -> tuple[BackfillWarning, ...]:
    indexed = _index_unique_facts(parsed_periods, facts_by_period)
    warnings: list[BackfillWarning] = []

    for prev_period, curr_period in pairwise(parsed_periods):
        prev_map = indexed[prev_period.raw]
        curr_map = indexed[curr_period.raw]
        for key, curr_value in curr_map.items():
            institution_code, concept_code, scope_code, period_kind = key
            if period_kind != "instant":
                continue
            prev_value = prev_map.get(key)
            if prev_value is not None and _is_large_change(prev_value, curr_value):
                warnings.append(
                    BackfillWarning(
                        code="large_change",
                        institution_code=institution_code,
                        concept_code=concept_code,
                        scope_code=scope_code,
                        previous_period=prev_period.raw,
                        current_period=curr_period.raw,
                        previous_value=prev_value,
                        current_value=curr_value,
                    )
                )

    period_set = {item.raw for item in parsed_periods}
    for curr_period in parsed_periods:
        if curr_period.month != 1:
            continue
        prev_dec = f"{curr_period.year - 1:04d}12"
        if prev_dec not in period_set:
            continue
        prev_map = indexed[prev_dec]
        curr_map = indexed[curr_period.raw]
        for key, curr_value in curr_map.items():
            institution_code, concept_code, scope_code, period_kind = key
            if period_kind != "duration":
                continue
            prev_value = prev_map.get(key)
            if prev_value is not None and _is_ytd_not_restarted(prev_value, curr_value):
                warnings.append(
                    BackfillWarning(
                        code="ytd_not_restarted",
                        institution_code=institution_code,
                        concept_code=concept_code,
                        scope_code=scope_code,
                        previous_period=prev_dec,
                        current_period=curr_period.raw,
                        previous_value=prev_value,
                        current_value=curr_value,
                    )
                )

    warnings.sort(
        key=lambda item: (
            item.current_period,
            item.code,
            item.institution_code,
            item.concept_code,
            item.scope_code,
        )
    )
    return tuple(warnings)


def build_backfill_report(
    connection: DatabaseConnection,
    *,
    source_code: str,
    periods: Sequence[str],
) -> BackfillQualityReport:
    """Inspect a CNBV backfill window in one read-only repeatable-read transaction."""
    if source_code != _SUPPORTED_SOURCE:
        raise BackfillReportError(
            "unsupported_source",
            f"Only {_SUPPORTED_SOURCE} is supported.",
        )
    parsed_periods = validate_periods(periods)
    period_codes = tuple(item.raw for item in parsed_periods)
    period_code_by_end = {_month_end(item): item.raw for item in parsed_periods}
    _require_idle_connection(connection)

    try:
        with connection.transaction():
            connection.execute("set transaction isolation level repeatable read, read only")
            connection.execute("set local role service_role")
            source_id = _load_source_id(connection, source_code)
            runs_by_period, period_by_run_id = _load_month_runs(
                connection,
                source_id=source_id,
                period_codes=period_codes,
            )
            window_status_by_period = _load_latest_window_status(
                connection,
                source_id=source_id,
                period_codes=period_codes,
            )
            facts_by_period = _load_observed_facts(
                connection,
                source_id=source_id,
                period_code_by_end=period_code_by_end,
            )
            publishable_by_period = _load_publishable_fact_ids(
                connection,
                source_id=source_id,
                period_code_by_end=period_code_by_end,
            )
            issues_by_period = _load_open_issues(
                connection,
                source_id=source_id,
                period_code_by_end=period_code_by_end,
                period_by_run_id=period_by_run_id,
            )
    except BackfillReportError:
        raise
    except psycopg.Error as exc:
        raise BackfillReportError(
            "database_failed",
            _database_summary("Database failure while building backfill quality report", exc),
        ) from None

    months = tuple(
        _build_month_report(
            period=code,
            runs=runs_by_period[code],
            observed_facts=facts_by_period[code],
            publishable_ids=publishable_by_period[code],
            open_issues=issues_by_period[code],
            latest_window_status=window_status_by_period.get(code),
        )
        for code in period_codes
    )
    warnings = _collect_warnings(parsed_periods, facts_by_period)
    return BackfillQualityReport(
        source_code=source_code,
        periods=months,
        warnings=warnings,
    )


def _format_month_label(period: str) -> str:
    return f"{period[:4]}-{period[4:]}" if len(period) == 6 else period


def _display_hash_prefix(item: MonthQualityReport) -> str:
    for run in (item.latest_completed_run, item.latest_run):
        if run is not None and run.rows_sha256 is not None:
            return run.rows_sha256[:12]
    return "-"


def _plain_decimal(value: Decimal) -> str:
    return format(value, "f")


def render_backfill_report_markdown(report: BackfillQualityReport) -> str:
    """Render one backfill quality report as a Markdown document."""
    window = (
        f"{_format_month_label(report.periods[0].period)} to "
        f"{_format_month_label(report.periods[-1].period)}"
        if report.periods
        else "empty"
    )
    lines = [
        f"# Backfill quality report: {report.source_code} ({window})",
        "",
        f"Ready to extend: {'yes' if report.ready else 'no'}",
        "",
        "| Month | Status | Values | Publishable | Pending | Open issues | Hash "
        "| rows_sha256 | Reasons | Notes |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for item in report.periods:
        reasons = ", ".join(item.reasons) if item.reasons else "-"
        notes = ", ".join(item.notes) if item.notes else "-"
        lines.append(
            f"| {item.period} | {item.status} | {item.observed_count}/{item.expected_count} "
            f"| {item.publishable_count} | {item.pending_count} | {item.open_issue_count} "
            f"| {item.hash_state} | {_display_hash_prefix(item)} | {reasons} | {notes} |"
        )

    missing_rows = [
        (item.period, entidad, idconcepto, saldo)
        for item in report.periods
        for entidad, idconcepto, saldo in item.missing_combinations
    ]
    if missing_rows:
        lines.extend(
            [
                "",
                "## Missing values",
                "",
                "| Month | Entidad | Concepto | Saldo |",
                "| --- | --- | --- | --- |",
            ]
        )
        for period, entidad, idconcepto, saldo in missing_rows:
            lines.append(f"| {period} | {entidad} | {idconcepto} | {saldo} |")

    if report.warnings:
        lines.extend(
            [
                "",
                "## Warnings",
                "",
                "| Warning | Bank | Concept | Scope | Previous month | Previous value "
                "| Current month | Current value |",
                "| --- | --- | --- | --- | --- | --- | --- | --- |",
            ]
        )
        for warning in report.warnings:
            lines.append(
                f"| {warning.code} | {warning.institution_code} | {warning.concept_code} "
                f"| {warning.scope_code} | {warning.previous_period} "
                f"| {_plain_decimal(warning.previous_value)} | {warning.current_period} "
                f"| {_plain_decimal(warning.current_value)} |"
            )

    return "\n".join(lines)
