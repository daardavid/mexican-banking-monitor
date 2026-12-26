"""Resumable per-month CNBV backfill runner backed by audited ingestion runs."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from typing import Final
from uuid import UUID

import psycopg
from psycopg import Connection

from mx_bank_monitor.config.models import SourceDefinition
from mx_bank_monitor.ingestion.artifacts import ArtifactStore
from mx_bank_monitor.ingestion.cnbv_historical_series import SourcePeriod
from mx_bank_monitor.ingestion.cnbv_period_window import (
    MIN_BACKFILL_PERIOD,
    PeriodSlice,
    PeriodWindow,
    parse_period_window,
    validate_periods,
)
from mx_bank_monitor.ingestion.cnbv_portfolio import ObservationOutcome
from mx_bank_monitor.ingestion.discovery import (
    DiscoveryError,
    ObservedRelease,
    ReleaseChange,
    SourceContractError,
    SourceSliceIncompleteError,
    is_audit_error_code,
    sanitize_summary,
)
from mx_bank_monitor.persistence import regulatory_slice
from mx_bank_monitor.persistence.regulatory_slice import RegulatorySliceError

PARSER_KEY = "cnbv_period_window"
PARSER_VERSION = "1"

_TRIGGER_KIND: Final = "backfill"
_HISTORICAL_ROLE: Final = "historical_series_data"
_FATAL_MONTH_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {
        "database_failed",
        "internal_error",
        "interrupted",
        "definitions_changed",
        "definitions_missing",
        "release_superseded",
        "concept_unresolved",
        "scope_unresolved",
        "label_mismatch",
    }
)


def newest_source_period(release: ObservedRelease) -> SourcePeriod:
    """Return the newest month in an observed package through the backfill parser."""
    return parse_period_window(release, (MIN_BACKFILL_PERIOD,)).source_period_max


@dataclass(frozen=True, slots=True)
class BackfillPeriodReport:
    period: str
    status: str
    ingestion_run_id: UUID
    row_count: int
    rows_sha256: str
    facts_inserted: int
    facts_accepted: int
    facts_pending: int
    facts_unchanged: int
    missing_count: int = 0
    error_code: str | None = None
    unregistered: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BackfillReport:
    window_ingestion_run_id: UUID
    release_identity_hash: str
    periods: tuple[BackfillPeriodReport, ...]

    @property
    def facts_inserted(self) -> int:
        return sum(item.facts_inserted for item in self.periods)

    @property
    def facts_accepted(self) -> int:
        return sum(item.facts_accepted for item in self.periods)

    @property
    def facts_pending(self) -> int:
        return sum(item.facts_pending for item in self.periods)

    @property
    def facts_unchanged(self) -> int:
        return sum(item.facts_unchanged for item in self.periods)

    @property
    def succeeded_count(self) -> int:
        return sum(1 for item in self.periods if item.status == "succeeded")

    @property
    def no_change_count(self) -> int:
        return sum(1 for item in self.periods if item.status == "no_change")

    @property
    def skipped_count(self) -> int:
        return sum(1 for item in self.periods if item.status == "skipped")

    @property
    def quarantined_count(self) -> int:
        return sum(1 for item in self.periods if item.status == "quarantined")

    @property
    def quarantined_periods(self) -> tuple[BackfillPeriodReport, ...]:
        return tuple(item for item in self.periods if item.status == "quarantined")


def _finalize_window_run(
    connection: Connection[tuple[object, ...]],
    ingestion_run_id: UUID,
    change: ReleaseChange,
) -> None:
    status = "no_change" if change is ReleaseChange.UNCHANGED else "succeeded"
    with connection.transaction():
        connection.execute("set local role service_role")
        connection.execute(
            """
            update audit.ingestion_runs
            set status = %s
            where ingestion_run_id = %s
            """,
            (status, ingestion_run_id),
        )


def _run_window(
    connection: Connection[tuple[object, ...]],
    outcome: ObservationOutcome,
    store: ArtifactStore,
    *,
    source: SourceDefinition,
    git_sha: str,
    period_codes: tuple[str, ...],
    parser_key: str,
    parser_version: str,
    closed_months_only: bool,
) -> tuple[
    regulatory_slice._RunContext,
    regulatory_slice._EvidenceContext,
    ObservedRelease,
    PeriodWindow,
]:
    window_params: dict[str, object] = {
        "kind": "backfill_window",
        "first_period": period_codes[0],
        "last_period": period_codes[-1],
    }
    try:
        window_run = regulatory_slice._start_run(
            connection,
            source=source,
            git_sha=git_sha,
            trigger_kind=_TRIGGER_KIND,
            parser_key=parser_key,
            parser_version=parser_version,
            parameters=window_params,
        )
    except RegulatorySliceError:
        raise
    except psycopg.Error as exc:
        raise RegulatorySliceError(
            "database_failed",
            regulatory_slice._database_summary(
                "Database failure while starting the backfill window run", exc
            ),
        ) from None
    except Exception as exc:
        raise RegulatorySliceError(
            "internal_error",
            "An unexpected internal error occurred while starting the backfill window run.",
        ) from exc

    run_finalized = False
    try:
        if outcome.failure is not None:
            try:
                regulatory_slice._record_observation_failure(
                    connection, window_run.ingestion_run_id, outcome.failure
                )
            except psycopg.Error:
                regulatory_slice._mark_run_failed(
                    connection,
                    window_run.ingestion_run_id,
                    outcome.failure.error_code,
                    outcome.failure.error_summary,
                )
            run_finalized = True
            raise RegulatorySliceError("observation_failed", outcome.failure.error_summary)

        release = outcome.release
        if release is None:
            raise RegulatorySliceError(
                "observation_failed",
                "Observation outcome did not include a release.",
            )
        if (
            release.discovered.source_code != source.code
            or release.discovered.source_definition_version != source.definition_version
        ):
            raise SourceContractError(
                "Observed release does not match the configured source definition."
            )

        stored_by_role = regulatory_slice._store_and_verify_artifacts(store, release.artifacts)
        evidence = regulatory_slice._persist_evidence(
            connection,
            run=window_run,
            release=release,
            stored_by_role=stored_by_role,
        )
        window = parse_period_window(release, period_codes)
        source_end = window.source_period_max
        last = window.slices[-1].period
        if (last.year, last.month) > (source_end.year, source_end.month):
            raise RegulatorySliceError(
                "window_beyond_source",
                f"The window ends in {last.raw}, but the source ends in {source_end.raw}.",
            )
        if closed_months_only and last == source_end:
            raise RegulatorySliceError(
                "window_beyond_source",
                f"The window ends in {last.raw}, the newest month of the source. "
                "Wait until the source holds a later month.",
            )
        _finalize_window_run(connection, window_run.ingestion_run_id, evidence.change)
        run_finalized = True
        return window_run, evidence, release, window
    except RegulatorySliceError as exc:
        if not run_finalized:
            regulatory_slice._mark_run_failed(
                connection, window_run.ingestion_run_id, exc.code, str(exc)
            )
        raise
    except DiscoveryError as exc:
        code = exc.code if is_audit_error_code(exc.code) else "internal_error"
        summary = sanitize_summary(str(exc)) or "Source discovery or parsing failed."
        if not run_finalized:
            regulatory_slice._mark_run_failed(
                connection, window_run.ingestion_run_id, code, summary
            )
        raise RegulatorySliceError(code, summary) from exc
    except psycopg.Error as exc:
        summary = regulatory_slice._database_summary(
            "Database failure during backfill window setup", exc
        )
        if not run_finalized:
            regulatory_slice._mark_run_failed(
                connection, window_run.ingestion_run_id, "database_failed", summary
            )
        raise RegulatorySliceError("database_failed", summary) from None
    except Exception as exc:
        summary = "An unexpected internal error occurred during backfill window setup."
        if not run_finalized:
            regulatory_slice._mark_run_failed(
                connection, window_run.ingestion_run_id, "internal_error", summary
            )
        raise RegulatorySliceError("internal_error", summary) from exc
    except BaseException:
        if not run_finalized:
            regulatory_slice._mark_run_failed(
                connection,
                window_run.ingestion_run_id,
                "interrupted",
                "The backfill window run was interrupted.",
            )
        raise


def _find_checkpoint(
    connection: Connection[tuple[object, ...]],
    *,
    window_run: regulatory_slice._RunContext,
    source_definition_version: int,
    period: str,
    rows_sha256: str,
    historical_artifact_id: UUID,
    source_release_id: UUID,
) -> UUID | None:
    with connection.transaction():
        connection.execute("set local role service_role")
        regulatory_slice._require_current_release(connection, source_release_id)
        row = connection.execute(
            """
            select run.ingestion_run_id
            from audit.ingestion_runs as run
            join audit.ingestion_run_artifacts as obs
              on obs.ingestion_run_id = run.ingestion_run_id
            where run.source_id = %s
              and run.source_definition_version = %s
              and run.trigger_kind = %s
              and run.status in ('succeeded', 'no_change')
              and run.parser_implementation_key = %s
              and run.parser_implementation_version = %s
              and run.identity_definition_hash = %s
              and run.parameters ->> 'kind' = 'backfill_period'
              and run.parameters ->> 'period' = %s
              and run.parameters ->> 'rows_sha256' = %s
              and obs.source_artifact_id = %s
              and not exists (
                  select 1
                  from audit.ingestion_runs as failed
                  where failed.source_id = run.source_id
                    and failed.trigger_kind = run.trigger_kind
                    and failed.status = 'failed'
                    and failed.parameters ->> 'kind' = 'backfill_period'
                    and failed.parameters ->> 'period' = run.parameters ->> 'period'
                    and failed.completed_at > run.completed_at
              )
            order by run.completed_at desc, run.created_at desc
            limit 1
            """,
            (
                window_run.source_id,
                source_definition_version,
                _TRIGGER_KIND,
                window_run.parser_key,
                window_run.parser_version,
                window_run.identity_definition_hash,
                period,
                rows_sha256,
                historical_artifact_id,
            ),
        ).fetchone()
    return None if row is None else regulatory_slice._as_uuid(row[0])


def _find_restart_target(
    connection: Connection[tuple[object, ...]],
    *,
    source_id: UUID,
    period: str,
) -> UUID | None:
    with connection.transaction():
        connection.execute("set local role service_role")
        row = connection.execute(
            """
            select ingestion_run_id, status
            from audit.ingestion_runs
            where source_id = %s
              and trigger_kind = %s
              and parameters ->> 'kind' = 'backfill_period'
              and parameters ->> 'period' = %s
              and status in ('failed', 'succeeded', 'no_change')
            order by completed_at desc, created_at desc
            limit 1
            """,
            (source_id, _TRIGGER_KIND, period),
        ).fetchone()
    if row is not None and regulatory_slice._as_str(row[1]) == "failed":
        return regulatory_slice._as_uuid(row[0])
    return None


def _quarantine_missing_period(
    connection: Connection[tuple[object, ...]],
    *,
    month_run: regulatory_slice._RunContext,
    evidence: regulatory_slice._EvidenceContext,
    release: ObservedRelease,
    period_slice: PeriodSlice,
    historical_artifact_id: UUID,
) -> BackfillPeriodReport:
    period = period_slice.period.raw
    summary = (
        f"Period {period} is incomplete ({len(period_slice.missing)} missing combinations)."
    )
    details: dict[str, object] = {
        "period": period,
        "error_summary": summary,
        "missing_combinations": [
            {"entidad": entidad, "idconcepto": idconcepto, "saldo": saldo}
            for entidad, idconcepto, saldo in period_slice.missing
        ],
    }
    error_code = SourceSliceIncompleteError.code
    lock_key = regulatory_slice._advisory_lock_key(
        release.discovered.source_code, release.discovered.release_family_key
    )
    with connection.transaction():
        connection.execute("set local role service_role")
        connection.execute(
            "select pg_catalog.pg_advisory_xact_lock(pg_catalog.hashtextextended(%s, 0))",
            (lock_key,),
        )
        regulatory_slice._require_current_release(connection, evidence.source_release_id)
        regulatory_slice._insert_run_artifact_observations(
            connection,
            ingestion_run_id=month_run.ingestion_run_id,
            release=release,
            artifact_id_by_role=evidence.artifact_id_by_role,
            result_by_role={artifact.artifact_role: "reused" for artifact in release.artifacts},
        )
        regulatory_slice._finish_failed_run(
            connection,
            month_run.ingestion_run_id,
            error_code,
            summary,
            issue_details=details,
            source_artifact_id=historical_artifact_id,
        )
    return BackfillPeriodReport(
        period=period,
        status="quarantined",
        ingestion_run_id=month_run.ingestion_run_id,
        row_count=len(period_slice.rows),
        rows_sha256=period_slice.rows_sha256,
        facts_inserted=0,
        facts_accepted=0,
        facts_pending=0,
        facts_unchanged=0,
        missing_count=len(period_slice.missing),
        error_code=error_code,
    )


def _quarantined_report(
    period_slice: PeriodSlice,
    ingestion_run_id: UUID,
    error_code: str,
) -> BackfillPeriodReport:
    return BackfillPeriodReport(
        period=period_slice.period.raw,
        status="quarantined",
        ingestion_run_id=ingestion_run_id,
        row_count=len(period_slice.rows),
        rows_sha256=period_slice.rows_sha256,
        facts_inserted=0,
        facts_accepted=0,
        facts_pending=0,
        facts_unchanged=0,
        missing_count=0,
        error_code=error_code,
    )


def _require_recorded(recorded: bool, period: str) -> None:
    """A month may count as quarantined only when its reason was stored."""
    if not recorded:
        raise RegulatorySliceError(
            "database_failed",
            f"Backfill stopped at period {period}: its failure could not be recorded.",
        )


def _start_period_run(
    connection: Connection[tuple[object, ...]],
    *,
    window_run: regulatory_slice._RunContext,
    period_slice: PeriodSlice,
    source: SourceDefinition,
    git_sha: str,
) -> regulatory_slice._RunContext:
    period = period_slice.period.raw
    try:
        restart_of = _find_restart_target(
            connection,
            source_id=window_run.source_id,
            period=period,
        )
        month_params: dict[str, object] = {
            "kind": "backfill_period",
            "window_ingestion_run_id": str(window_run.ingestion_run_id),
            "period": period,
            "row_count": len(period_slice.rows),
            "rows_sha256": period_slice.rows_sha256,
            "values_sha256": period_slice.values_sha256,
        }
        if period_slice.unregistered:
            month_params["unregistered_institutions"] = list(period_slice.unregistered)
        return regulatory_slice._start_run(
            connection,
            source=source,
            git_sha=git_sha,
            trigger_kind=_TRIGGER_KIND,
            parser_key=window_run.parser_key,
            parser_version=window_run.parser_version,
            parameters=month_params,
            restart_of_ingestion_run_id=restart_of,
        )
    except RegulatorySliceError as exc:
        raise RegulatorySliceError(
            exc.code, f"Backfill stopped at period {period}: {exc}"
        ) from exc
    except psycopg.Error as exc:
        raise RegulatorySliceError(
            "database_failed",
            regulatory_slice._database_summary(
                f"Backfill stopped at period {period}: database failure while starting run", exc
            ),
        ) from None
    except Exception as exc:
        raise RegulatorySliceError(
            "internal_error",
            f"Backfill stopped at period {period}: unexpected internal error while starting run.",
        ) from exc


def _process_period(
    connection: Connection[tuple[object, ...]],
    *,
    window_run: regulatory_slice._RunContext,
    evidence: regulatory_slice._EvidenceContext,
    release: ObservedRelease,
    window: PeriodWindow,
    period_slice: PeriodSlice,
    source: SourceDefinition,
    git_sha: str,
    resume: bool,
) -> BackfillPeriodReport:
    period = period_slice.period.raw
    historical_artifact_id = evidence.artifact_id_by_role[_HISTORICAL_ROLE]

    if resume and not period_slice.missing:
        try:
            checkpoint_id = _find_checkpoint(
                connection,
                window_run=window_run,
                source_definition_version=source.definition_version,
                period=period,
                rows_sha256=period_slice.rows_sha256,
                historical_artifact_id=historical_artifact_id,
                source_release_id=evidence.source_release_id,
            )
        except RegulatorySliceError as exc:
            raise RegulatorySliceError(
                exc.code, f"Backfill stopped at period {period}: {exc}"
            ) from exc
        except psycopg.Error as exc:
            raise RegulatorySliceError(
                "database_failed",
                regulatory_slice._database_summary(
                    f"Backfill stopped at period {period}: database failure checking checkpoint",
                    exc,
                ),
            ) from None
        if checkpoint_id is not None:
            return BackfillPeriodReport(
                period=period,
                status="skipped",
                ingestion_run_id=checkpoint_id,
                row_count=len(period_slice.rows),
                rows_sha256=period_slice.rows_sha256,
                facts_inserted=0,
                facts_accepted=0,
                facts_pending=0,
                facts_unchanged=0,
            )

    month_run = _start_period_run(
        connection,
        window_run=window_run,
        period_slice=period_slice,
        source=source,
        git_sha=git_sha,
    )
    try:
        if month_run.identity_definition_hash != window_run.identity_definition_hash:
            raise RegulatorySliceError(
                "definitions_changed",
                "Institution definitions changed while the backfill was in progress.",
            )
        if period_slice.missing:
            quarantined = _quarantine_missing_period(
                connection,
                month_run=month_run,
                evidence=evidence,
                release=release,
                period_slice=period_slice,
                historical_artifact_id=historical_artifact_id,
            )
            return quarantined

        reporting = {row.entidad for row in period_slice.rows}
        fact_slice = regulatory_slice._FactSliceInput(
            concept_catalog_rows=window.concept_catalog_rows,
            # A bank that does not report this month has no registration to check its label against.
            institution_catalog_rows=tuple(
                row for row in window.institution_catalog_rows if row.entidad in reporting
            ),
            rows=period_slice.rows,
            source_period_max=window.source_period_max,
            newest_target_period=period_slice.period,
        )
        slice_report = regulatory_slice._persist_facts_and_finalize(
            connection,
            run=month_run,
            evidence=evidence,
            release=release,
            fact_slice=fact_slice,
            source=source,
            git_sha=git_sha,
            record_reused_artifacts=True,
        )
        return BackfillPeriodReport(
            period=period,
            status=slice_report.status,
            ingestion_run_id=month_run.ingestion_run_id,
            row_count=len(period_slice.rows),
            rows_sha256=period_slice.rows_sha256,
            facts_inserted=slice_report.facts_inserted,
            facts_accepted=slice_report.facts_accepted,
            facts_pending=slice_report.facts_pending,
            facts_unchanged=slice_report.facts_unchanged,
        )
    except RegulatorySliceError as exc:
        recorded = regulatory_slice._mark_run_failed(
            connection,
            month_run.ingestion_run_id,
            exc.code,
            str(exc),
            issue_details={"period": period, "error_summary": str(exc)},
            source_artifact_id=historical_artifact_id,
        )
        if exc.code in _FATAL_MONTH_ERROR_CODES:
            raise RegulatorySliceError(
                exc.code, f"Backfill stopped at period {period}: {exc}"
            ) from exc
        _require_recorded(recorded, period)
        return _quarantined_report(period_slice, month_run.ingestion_run_id, exc.code)
    except DiscoveryError as exc:
        code = exc.code if is_audit_error_code(exc.code) else "internal_error"
        summary = sanitize_summary(str(exc)) or "Source discovery or parsing failed."
        recorded = regulatory_slice._mark_run_failed(
            connection,
            month_run.ingestion_run_id,
            code,
            summary,
            issue_details={"period": period, "error_summary": summary},
            source_artifact_id=historical_artifact_id,
        )
        if code in _FATAL_MONTH_ERROR_CODES:
            raise RegulatorySliceError(
                code, f"Backfill stopped at period {period}: {summary}"
            ) from exc
        _require_recorded(recorded, period)
        return _quarantined_report(period_slice, month_run.ingestion_run_id, code)
    except psycopg.Error as exc:
        summary = regulatory_slice._database_summary(
            f"Backfill stopped at period {period}: database failure", exc
        )
        regulatory_slice._mark_run_failed(
            connection, month_run.ingestion_run_id, "database_failed", summary
        )
        raise RegulatorySliceError("database_failed", summary) from None
    except Exception as exc:
        summary = f"Backfill stopped at period {period}: unexpected internal error."
        regulatory_slice._mark_run_failed(
            connection, month_run.ingestion_run_id, "internal_error", summary
        )
        raise RegulatorySliceError("internal_error", summary) from exc
    except BaseException:
        regulatory_slice._mark_run_failed(
            connection,
            month_run.ingestion_run_id,
            "interrupted",
            f"Backfill interrupted at period {period}.",
        )
        raise


def run_backfill(
    connection: Connection[tuple[object, ...]],
    outcome: ObservationOutcome,
    store: ArtifactStore,
    *,
    source: SourceDefinition,
    git_sha: str,
    periods: Sequence[str],
    resume: bool = True,
    closed_months_only: bool = False,
    on_period: Callable[[BackfillPeriodReport], None] | None = None,
) -> BackfillReport:
    """Run one audited window parse followed by one resumable run per month.

    ``closed_months_only`` refuses, before any month is written, a window that includes the newest
    month of the source: its facts would stay pending until a person reviews each one.

    ``on_period`` receives each finished month, so its result is known even if a later month
    stops the load.
    """
    parsed_periods = validate_periods(periods)
    period_codes = tuple(item.raw for item in parsed_periods)
    regulatory_slice._require_idle_connection(connection)

    window_run, evidence, release, window = _run_window(
        connection,
        outcome,
        store,
        source=source,
        git_sha=git_sha,
        period_codes=period_codes,
        parser_key=PARSER_KEY,
        parser_version=PARSER_VERSION,
        closed_months_only=closed_months_only,
    )

    reports: list[BackfillPeriodReport] = []
    for period_slice in window.slices:
        report = _process_period(
            connection,
            window_run=window_run,
            evidence=evidence,
            release=release,
            window=window,
            period_slice=period_slice,
            source=source,
            git_sha=git_sha,
            resume=resume,
        )
        report = replace(report, unregistered=period_slice.unregistered)
        reports.append(report)
        if on_period is not None:
            on_period(report)
    return BackfillReport(
        window_ingestion_run_id=window_run.ingestion_run_id,
        release_identity_hash=release.release_identity_hash,
        periods=tuple(reports),
    )
