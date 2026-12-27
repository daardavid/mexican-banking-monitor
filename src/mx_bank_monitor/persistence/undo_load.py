"""Undo one CNBV load by appending human REVOKE decisions in batches, or restore that undo."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import Final
from uuid import UUID

import psycopg
from psycopg import pq

from mx_bank_monitor.ingestion.discovery import is_audit_error_code, sanitize_summary
from mx_bank_monitor.persistence.quality_issues import validate_actor_key, validate_reason

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

_GIT_SHA_RE: Final = re.compile(r"^[0-9a-f]{40}$")
_MAX_WINDOW: Final = timedelta(hours=24)
_MAX_BATCH_SIZE: Final = 2000


class UndoLoadError(RuntimeError):
    """Auditable undo error carrying a safe error code and summary."""

    def __init__(self, code: str, summary: str) -> None:
        if not is_audit_error_code(code):
            raise ValueError(f"invalid audit error code: {code!r}")
        cleaned = sanitize_summary(summary) or "Undo load operation failed."
        self.code = code
        self.summary = cleaned
        super().__init__(cleaned)


@dataclass(frozen=True, slots=True)
class LoadSelection:
    source_code: str
    git_sha: str
    since: datetime
    until: datetime
    # A killed process leaves its run as running forever. A person must check that it is dead.
    include_unfinished: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.source_code, str) or not self.source_code.strip():
            raise ValueError("source_code must not be blank.")
        if not isinstance(self.git_sha, str) or _GIT_SHA_RE.fullmatch(self.git_sha) is None:
            raise ValueError("git_sha must be 40 lowercase hexadecimal characters.")
        for label, value in (("since", self.since), ("until", self.until)):
            if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(f"{label} must be a timezone-aware datetime.")
        if self.since >= self.until:
            raise ValueError("since must be before until.")
        if self.until - self.since > _MAX_WINDOW:
            raise ValueError("the selected window must be at most 24 hours.")


@dataclass(frozen=True, slots=True)
class LoadSummary:
    window_run: UUID
    first_period: str
    last_period: str
    runs: int
    first_run_started_at: datetime
    last_run_started_at: datetime
    facts: int
    accepted_by_system: int
    accepted_by_person: int
    already_revoked: int
    other: int
    fact_ids_sha256: str
    public_rows_affected: int
    public_rows_total: int

    @property
    def first_started_at(self) -> datetime:
        return self.first_run_started_at

    @property
    def last_started_at(self) -> datetime:
        return self.last_run_started_at


@dataclass(frozen=True, slots=True)
class UndoReport:
    window_run: UUID
    first_period: str
    last_period: str
    runs: int
    first_run_started_at: datetime
    last_run_started_at: datetime
    facts: int
    accepted_by_system: int
    accepted_by_person: int
    already_revoked: int
    other: int
    fact_ids_sha256: str
    public_rows_affected: int
    public_rows_total: int
    revoked: int
    restored: int
    batches: int
    public_rows_remaining: int

    @property
    def summary(self) -> LoadSummary:
        return LoadSummary(
            window_run=self.window_run,
            first_period=self.first_period,
            last_period=self.last_period,
            runs=self.runs,
            first_run_started_at=self.first_run_started_at,
            last_run_started_at=self.last_run_started_at,
            facts=self.facts,
            accepted_by_system=self.accepted_by_system,
            accepted_by_person=self.accepted_by_person,
            already_revoked=self.already_revoked,
            other=self.other,
            fact_ids_sha256=self.fact_ids_sha256,
            public_rows_affected=self.public_rows_affected,
            public_rows_total=self.public_rows_total,
        )


def _require_idle_connection(connection: DatabaseConnection) -> None:
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise UndoLoadError(
            "database_failed",
            "Connection must not have an open transaction.",
        )


def _database_summary(message: str, error: psycopg.Error) -> str:
    """Describe a driver error by SQLSTATE only: its text can quote row values."""
    return f"{message} (SQLSTATE {error.sqlstate or 'none'})."


def _as_int(value: object) -> int:
    if type(value) is int:
        return value
    raise UndoLoadError("database_failed", "Unexpected database integer type.")


def _as_str(value: object) -> str:
    if isinstance(value, str):
        return value
    raise UndoLoadError("database_failed", "Unexpected database text type.")


def _as_optional_str(value: object) -> str | None:
    return None if value is None else _as_str(value)


def _as_uuid(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    raise UndoLoadError("database_failed", "Unexpected database identifier type.")


def _as_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    raise UndoLoadError("database_failed", "Unexpected database timestamp type.")


def _fact_ids_sha256(fact_ids: Sequence[int]) -> str:
    payload = "\n".join(str(item) for item in sorted(fact_ids))
    return sha256(payload.encode("ascii")).hexdigest()


def _inspect(
    connection: DatabaseConnection,
    selection: LoadSelection,
    undone_by: tuple[str, str] | None = None,
) -> tuple[LoadSummary, tuple[int, ...], tuple[int, ...]]:
    """Summarize the load and list its automatic accepts and the facts of one earlier undo."""
    try:
        with connection.transaction():
            connection.execute("set transaction isolation level repeatable read, read only")
            connection.execute("set local role service_role")

            # The database clock dates the runs, so it also decides what the future is.
            future = connection.execute(
                "select %s::timestamptz > pg_catalog.clock_timestamp()", (selection.until,)
            ).fetchone()
            if future is None or future[0] is not False:
                raise UndoLoadError("until_in_future", "until must not be in the future.")

            run_rows = connection.execute(
                """
                select
                    run.ingestion_run_id,
                    run.git_sha,
                    run.trigger_kind,
                    run.status,
                    run.started_at,
                    run.parameters ->> 'kind',
                    run.parameters ->> 'window_ingestion_run_id',
                    run.parameters ->> 'first_period',
                    run.parameters ->> 'last_period'
                from audit.ingestion_runs as run
                join evidence.sources as source
                  on source.source_id = run.source_id
                where source.source_code = %s
                  and run.started_at >= %s
                  and run.started_at < %s
                order by run.started_at, run.ingestion_run_id
                """,
                (selection.source_code, selection.since, selection.until),
            ).fetchall()
            if not run_rows:
                raise UndoLoadError(
                    "no_runs",
                    "No ingestion run started in the selected window.",
                )

            window_runs: list[tuple[UUID, str, str]] = []
            parents: set[str | None] = set()
            run_ids: list[UUID] = []
            starts: list[datetime] = []
            for row in run_rows:
                run_id = _as_uuid(row[0])
                git_sha = _as_str(row[1])
                trigger_kind = _as_str(row[2])
                status = _as_str(row[3])
                started_at = _as_datetime(row[4])
                if git_sha != selection.git_sha:
                    raise UndoLoadError(
                        "git_sha_mismatch",
                        "An ingestion run in the selected window has another git_sha.",
                    )
                if trigger_kind != "backfill":
                    raise UndoLoadError(
                        "not_backfill",
                        "An ingestion run in the selected window is not a backfill.",
                    )
                if status == "running" and not selection.include_unfinished:
                    raise UndoLoadError(
                        "run_running",
                        "An ingestion run in the selected window is still running.",
                    )
                if row[5] == "backfill_window":
                    window_runs.append((run_id, _as_str(row[7]), _as_str(row[8])))
                else:
                    parents.add(_as_optional_str(row[6]))
                run_ids.append(run_id)
                starts.append(started_at)

            if len(window_runs) != 1 or parents - {str(window_runs[0][0])}:
                raise UndoLoadError(
                    "not_one_load",
                    "The selected window must contain exactly one load, from its first run. "
                    f"It contains the start of {len(window_runs)}.",
                )
            window_run, first_period, last_period = window_runs[0]
            outside = connection.execute(
                """
                select count(*)
                from audit.ingestion_runs as run
                where run.parameters ->> 'window_ingestion_run_id' = %s
                  and run.ingestion_run_id <> all(%s::uuid[])
                """,
                (str(window_run), run_ids),
            ).fetchone()
            if outside is None or _as_int(outside[0]) > 0:
                raise UndoLoadError(
                    "partial_load",
                    "The selected window leaves out some runs of the load. Use a later until.",
                )

            fact_rows = connection.execute(
                """
                select
                    fact.reported_fact_id,
                    head.decision,
                    head.actor_kind,
                    head.human_actor_key,
                    head.reason
                from reported.reported_facts as fact
                left join audit.effective_review_decisions as effective
                  on effective.reported_fact_id = fact.reported_fact_id
                left join audit.review_decisions as head
                  on head.review_decision_id = effective.review_decision_id
                where fact.ingestion_run_id = any(%s::uuid[])
                order by fact.reported_fact_id
                """,
                (run_ids,),
            ).fetchall()

            fact_ids: list[int] = []
            accepted_system_ids: list[int] = []
            undone_ids: list[int] = []
            accepted_by_system = 0
            accepted_by_person = 0
            already_revoked = 0
            other = 0
            for row in fact_rows:
                fact_id = _as_int(row[0])
                decision = _as_optional_str(row[1])
                actor_kind = _as_optional_str(row[2])
                fact_ids.append(fact_id)
                if decision == "ACCEPT" and actor_kind == "SYSTEM_POLICY":
                    accepted_by_system += 1
                    accepted_system_ids.append(fact_id)
                elif decision == "ACCEPT" and actor_kind == "HUMAN":
                    accepted_by_person += 1
                elif decision == "REVOKE":
                    already_revoked += 1
                    if undone_by is not None and (row[3], row[4]) == undone_by:
                        undone_ids.append(fact_id)
                else:
                    other += 1

            if accepted_system_ids:
                public_affected_row = connection.execute(
                    """
                    select count(distinct published.metric_observation_id)
                    from public.regulatory_bank_metrics_v1 as published
                    join metrics.metric_observation_inputs as input
                      on input.metric_observation_id = published.metric_observation_id
                    where input.reported_fact_id = any(%s::bigint[])
                    """,
                    (accepted_system_ids,),
                ).fetchone()
                if public_affected_row is None:
                    raise UndoLoadError(
                        "database_failed",
                        "Failed to count affected public metrics rows.",
                    )
                public_rows_affected = _as_int(public_affected_row[0])
            else:
                public_rows_affected = 0

            public_total_row = connection.execute(
                "select count(*) from public.regulatory_bank_metrics_v1"
            ).fetchone()
            if public_total_row is None:
                raise UndoLoadError(
                    "database_failed",
                    "Failed to count public metrics rows.",
                )
            public_rows_total = _as_int(public_total_row[0])
    except UndoLoadError:
        raise
    except psycopg.Error as exc:
        raise UndoLoadError(
            "database_failed",
            _database_summary("Database failure while inspecting the load", exc),
        ) from None

    summary = LoadSummary(
        window_run=window_run,
        first_period=first_period,
        last_period=last_period,
        runs=len(run_ids),
        first_run_started_at=starts[0],
        last_run_started_at=starts[-1],
        facts=len(fact_ids),
        accepted_by_system=accepted_by_system,
        accepted_by_person=accepted_by_person,
        already_revoked=already_revoked,
        other=other,
        fact_ids_sha256=_fact_ids_sha256(fact_ids),
        public_rows_affected=public_rows_affected,
        public_rows_total=public_rows_total,
    )
    return summary, tuple(sorted(accepted_system_ids)), tuple(sorted(undone_ids))


def inspect_load(connection: DatabaseConnection, selection: LoadSelection) -> LoadSummary:
    """Inspect a load in a read-only transaction without changing anything."""
    _require_idle_connection(connection)
    summary, _, _ = _inspect(connection, selection)
    return summary


def _public_rows_total(connection: DatabaseConnection) -> int:
    try:
        with connection.transaction():
            connection.execute("set transaction isolation level repeatable read, read only")
            connection.execute("set local role service_role")
            row = connection.execute(
                "select count(*) from public.regulatory_bank_metrics_v1"
            ).fetchone()
    except psycopg.Error as exc:
        raise UndoLoadError(
            "database_failed",
            _database_summary("Database failure while counting public metrics rows", exc),
        ) from None
    if row is None:
        raise UndoLoadError("database_failed", "Failed to count public metrics rows.")
    return _as_int(row[0])


def _has_open_blocker(connection: DatabaseConnection, fact_ids: Sequence[int]) -> bool:
    try:
        with connection.transaction():
            connection.execute("set transaction isolation level repeatable read, read only")
            connection.execute("set local role service_role")
            return (
                connection.execute(
                    "select 1 from audit.open_quality_issues "
                    "where severity = 'BLOCKER' and reported_fact_id = any(%s::bigint[]) limit 1",
                    (list(fact_ids),),
                ).fetchone()
                is not None
            )
    except psycopg.Error as exc:
        raise UndoLoadError(
            "database_failed",
            _database_summary("Database failure while reading quality issues", exc),
        ) from None


def undo_load(
    connection: DatabaseConnection,
    selection: LoadSelection,
    *,
    expected_facts: int,
    expected_sha256: str,
    actor_key: str,
    reason: str,
    batch_size: int = 1000,
    restore_reason: str | None = None,
) -> UndoReport:
    """Revoke the automatic accepts of one inspected load in committed batches.

    With restore_reason, accept again only the facts that an earlier undo revoked with that same
    reason and actor.
    """
    _require_idle_connection(connection)
    if type(batch_size) is not int or not 1 <= batch_size <= _MAX_BATCH_SIZE:
        raise UndoLoadError(
            "invalid_batch_size",
            f"batch_size must be between 1 and {_MAX_BATCH_SIZE}.",
        )
    if type(expected_facts) is not int or expected_facts < 0:
        raise UndoLoadError(
            "invalid_expectation",
            "expected_facts must be a non-negative integer.",
        )
    try:
        validated_actor = validate_actor_key(actor_key)
        trimmed_reason = validate_reason(reason)
        undone_by = (
            None if restore_reason is None else (validated_actor, validate_reason(restore_reason))
        )
    except ValueError as exc:
        raise UndoLoadError("invalid_review_decision", str(exc)) from None

    summary, accepted_ids, undone_ids = _inspect(connection, selection, undone_by)
    candidate_ids = accepted_ids if undone_by is None else undone_ids
    if summary.facts != expected_facts or summary.fact_ids_sha256 != expected_sha256:
        raise UndoLoadError(
            "load_changed",
            "The selected load does not match the expected fact count and sha256; "
            "nothing was changed.",
        )

    if undone_by is not None and not undone_ids and summary.already_revoked > 0:
        raise UndoLoadError(
            "nothing_to_restore",
            "No revoked fact of this load has that actor and that exact reason.",
        )
    if undone_by is not None and _has_open_blocker(connection, undone_ids):
        raise UndoLoadError(
            "open_blocker",
            "A fact of the undo has an open BLOCKER quality issue; nothing was changed.",
        )

    decision, head_decision, head_actor = (
        ("REVOKE", "ACCEPT", "SYSTEM_POLICY")
        if undone_by is None
        else ("ACCEPT", "REVOKE", "HUMAN")
    )
    changed = 0
    batches = 0
    for start in range(0, len(candidate_ids), batch_size):
        batch = list(candidate_ids[start : start + batch_size])
        try:
            with connection.transaction():
                connection.execute("set transaction isolation level read committed")
                connection.execute("set local role service_role")
                inserted = connection.execute(
                    """
                    insert into audit.review_decisions (
                        reported_fact_id,
                        decision,
                        decided_at,
                        actor_kind,
                        human_actor_key,
                        policy_implementation_key,
                        policy_implementation_version,
                        policy_git_sha,
                        reason,
                        corrects_review_decision_id
                    )
                    select
                        fact.reported_fact_id,
                        %s,
                        pg_catalog.clock_timestamp(),
                        'HUMAN',
                        %s,
                        null,
                        null,
                        null,
                        %s,
                        head.review_decision_id
                    from reported.reported_facts as fact
                    join audit.effective_review_decisions as effective
                      on effective.reported_fact_id = fact.reported_fact_id
                    join audit.review_decisions as head
                      on head.review_decision_id = effective.review_decision_id
                    where fact.reported_fact_id = any(%s::bigint[])
                      and effective.decision = %s
                      and head.actor_kind = %s
                    order by fact.reported_fact_id
                    """,
                    (
                        decision,
                        validated_actor,
                        trimmed_reason,
                        batch,
                        head_decision,
                        head_actor,
                    ),
                ).rowcount
        except psycopg.Error as exc:
            raise UndoLoadError(
                "database_failed",
                f"Undo load stopped after {changed} facts were changed; "
                f"run the command again to repeat the rest. "
                f"({_database_summary('Database failure while writing a batch', exc)})",
            ) from None
        changed += inserted
        batches += 1

    remaining = _public_rows_total(connection)
    return UndoReport(
        window_run=summary.window_run,
        first_period=summary.first_period,
        last_period=summary.last_period,
        runs=summary.runs,
        first_run_started_at=summary.first_run_started_at,
        last_run_started_at=summary.last_run_started_at,
        facts=summary.facts,
        accepted_by_system=summary.accepted_by_system,
        accepted_by_person=summary.accepted_by_person,
        already_revoked=summary.already_revoked,
        other=summary.other,
        fact_ids_sha256=summary.fact_ids_sha256,
        public_rows_affected=summary.public_rows_affected,
        public_rows_total=summary.public_rows_total,
        revoked=changed if undone_by is None else 0,
        restored=0 if undone_by is None else changed,
        batches=batches,
        public_rows_remaining=remaining,
    )
