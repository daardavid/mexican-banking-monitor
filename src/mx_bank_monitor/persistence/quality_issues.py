"""Persistence for quality issues and human or policy resolutions (ADR 0014)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

import psycopg
from psycopg import errors, pq

from mx_bank_monitor.ingestion.discovery import is_audit_error_code, sanitize_summary
from mx_bank_monitor.persistence.definitions import canonical_json

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

_ACTOR_KEY_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
_FLAG_SEVERITIES = frozenset({"BLOCKER", "REVIEW"})
_ALREADY_RESOLVED_MESSAGE = "Quality issue is already resolved."


class QualityIssueError(RuntimeError):
    """Auditable quality issue error carrying a safe error code and summary."""

    def __init__(self, code: str, summary: str) -> None:
        if not is_audit_error_code(code):
            raise ValueError(f"invalid audit error code: {code!r}")
        cleaned = sanitize_summary(summary) or "Quality issue operation failed."
        self.code = code
        self.summary = cleaned
        super().__init__(cleaned)


@dataclass(frozen=True, slots=True)
class OpenQualityIssue:
    id: int
    severity: str
    code: str
    detected_at: datetime
    reported_fact_id: int | None
    ingestion_run_id: UUID | None
    calculation_run_id: UUID | None
    details: dict[str, object]


def _has_control_char(value: str) -> bool:
    return any(unicodedata.category(char) == "Cc" or char in "\u2028\u2029" for char in value)


def validate_actor_key(actor_key: str) -> str:
    """Validate a human actor key against the database constraint."""
    if len(actor_key) > 128 or _ACTOR_KEY_RE.fullmatch(actor_key) is None:
        raise ValueError("Invalid human actor key.")
    return actor_key


def validate_reason(reason: str) -> str:
    """Trim and validate a human reason against the database constraint."""
    trimmed = reason.strip()
    if not trimmed or len(trimmed) > 512 or _has_control_char(trimmed):
        raise ValueError("Reason must be 1 to 512 characters with no control characters.")
    return trimmed


def _require_idle_connection(connection: DatabaseConnection) -> None:
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise QualityIssueError(
            "database_failed",
            "Connection must not have an open transaction.",
        )


def _database_summary(message: str, error: psycopg.Error) -> str:
    """Describe a driver error by SQLSTATE only: its text can quote row values."""
    return f"{message} (SQLSTATE {error.sqlstate or 'none'})."


def _as_int(value: object) -> int:
    if type(value) is int:
        return value
    raise QualityIssueError("database_failed", "Unexpected database integer type.")


def _as_str(value: object) -> str:
    if isinstance(value, str):
        return value
    raise QualityIssueError("database_failed", "Unexpected database text type.")


def _as_uuid(value: object) -> UUID:
    if isinstance(value, UUID):
        return value
    raise QualityIssueError("database_failed", "Unexpected database identifier type.")


def _as_datetime(value: object) -> datetime:
    if isinstance(value, datetime):
        return value
    raise QualityIssueError("database_failed", "Unexpected database timestamp type.")


def _as_json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return value
    raise QualityIssueError("database_failed", "Unexpected database JSON object type.")


def insert_issue(
    connection: DatabaseConnection,
    *,
    code: str,
    severity: str,
    details: Mapping[str, object],
    ingestion_run_id: UUID | None = None,
    source_artifact_id: UUID | None = None,
    reported_fact_id: int | None = None,
    calculation_run_id: UUID | None = None,
) -> int:
    """Insert one quality issue inside the caller's transaction."""
    row = connection.execute(
        """
        insert into audit.quality_issues (
            issue_code,
            severity,
            details,
            ingestion_run_id,
            source_artifact_id,
            reported_fact_id,
            calculation_run_id
        )
        values (%s, %s, %s::jsonb, %s, %s, %s, %s)
        returning quality_issue_id
        """,
        (
            code,
            severity,
            canonical_json(dict(details)),
            ingestion_run_id,
            source_artifact_id,
            reported_fact_id,
            calculation_run_id,
        ),
    ).fetchone()
    if row is None:
        raise QualityIssueError("database_failed", "Failed to insert quality issue.")
    return _as_int(row[0])


def flag_fact(
    connection: DatabaseConnection,
    *,
    reported_fact_id: int,
    severity: str,
    code: str,
    actor_key: str,
    reason: str,
) -> int:
    """Flag a reported fact with a BLOCKER or REVIEW issue, revoking it if accepted."""
    _require_idle_connection(connection)
    if severity not in _FLAG_SEVERITIES:
        raise QualityIssueError("invalid_issue", "Severity must be BLOCKER or REVIEW.")
    if not is_audit_error_code(code):
        raise QualityIssueError("invalid_issue", "Invalid quality issue code.")
    try:
        validate_actor_key(actor_key)
        trimmed_reason = validate_reason(reason)
    except ValueError as exc:
        raise QualityIssueError("invalid_issue", str(exc)) from None

    try:
        with connection.transaction():
            connection.execute("set transaction isolation level read committed")
            connection.execute("set local role service_role")
            connection.execute(
                "select pg_catalog.pg_advisory_xact_lock(%s)",
                (reported_fact_id,),
            )
            fact_row = connection.execute(
                """
                select 1
                from reported.reported_facts
                where reported_fact_id = %s
                """,
                (reported_fact_id,),
            ).fetchone()
            if fact_row is None:
                raise QualityIssueError("fact_not_found", "Reported fact was not found.")

            issue_id = insert_issue(
                connection,
                code=code,
                severity=severity,
                details={"actor": actor_key, "reason": trimmed_reason},
                reported_fact_id=reported_fact_id,
            )

            head_row = connection.execute(
                """
                select review_decision_id, decision
                from audit.effective_review_decisions
                where reported_fact_id = %s
                """,
                (reported_fact_id,),
            ).fetchone()
            if head_row is not None and _as_str(head_row[1]) == "ACCEPT":
                head_id = _as_int(head_row[0])
                connection.execute(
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
                    values (
                        %s,
                        'REVOKE',
                        pg_catalog.clock_timestamp(),
                        'HUMAN',
                        %s,
                        null,
                        null,
                        null,
                        %s,
                        %s
                    )
                    """,
                    (reported_fact_id, actor_key, trimmed_reason, head_id),
                )
            return issue_id
    except QualityIssueError:
        raise
    except psycopg.Error as exc:
        raise QualityIssueError(
            "database_failed",
            _database_summary("Database failure while flagging a fact", exc),
        ) from None


def _ensure_issue_open(connection: DatabaseConnection, quality_issue_id: int) -> None:
    row = connection.execute(
        """
        select exists (
            select 1
            from audit.quality_issue_resolutions as resolution
            where resolution.quality_issue_id = issue.quality_issue_id
        )
        from audit.quality_issues as issue
        where issue.quality_issue_id = %s
        """,
        (quality_issue_id,),
    ).fetchone()
    if row is None:
        raise QualityIssueError("issue_not_found", "Quality issue was not found.")
    if bool(row[0]):
        raise QualityIssueError("issue_already_resolved", _ALREADY_RESOLVED_MESSAGE)


def resolve_issue(
    connection: DatabaseConnection,
    *,
    quality_issue_id: int,
    actor_key: str,
    reason: str,
) -> None:
    """Resolve one open quality issue as a human actor without recording a review decision."""
    _require_idle_connection(connection)
    try:
        validate_actor_key(actor_key)
        trimmed_reason = validate_reason(reason)
    except ValueError as exc:
        raise QualityIssueError("invalid_issue", str(exc)) from None

    try:
        with connection.transaction():
            connection.execute("set local role service_role")
            _ensure_issue_open(connection, quality_issue_id)
            connection.execute(
                """
                insert into audit.quality_issue_resolutions (
                    quality_issue_id,
                    actor_kind,
                    human_actor_key,
                    policy_implementation_key,
                    policy_implementation_version,
                    policy_git_sha,
                    reason,
                    review_decision_id
                )
                values (%s, 'HUMAN', %s, null, null, null, %s, null)
                """,
                (quality_issue_id, actor_key, trimmed_reason),
            )
    except QualityIssueError:
        raise
    except errors.UniqueViolation:
        raise QualityIssueError("issue_already_resolved", _ALREADY_RESOLVED_MESSAGE) from None
    except psycopg.Error as exc:
        raise QualityIssueError(
            "database_failed",
            _database_summary("Database failure while resolving a quality issue", exc),
        ) from None


def list_open_issues(connection: DatabaseConnection) -> list[OpenQualityIssue]:
    """Return every unresolved quality issue, ordered blockers, review, warnings, then id."""
    _require_idle_connection(connection)
    try:
        with connection.transaction():
            connection.execute("set local role service_role")
            rows = connection.execute(
                """
                select
                    quality_issue_id,
                    severity,
                    issue_code,
                    detected_at,
                    reported_fact_id,
                    ingestion_run_id,
                    calculation_run_id,
                    details
                from audit.open_quality_issues
                order by
                    case severity
                        when 'BLOCKER' then 0
                        when 'REVIEW' then 1
                        else 2
                    end,
                    quality_issue_id
                """
            ).fetchall()
    except psycopg.Error as exc:
        raise QualityIssueError(
            "database_failed",
            _database_summary("Database failure while listing open quality issues", exc),
        ) from None

    return [
        OpenQualityIssue(
            id=_as_int(row[0]),
            severity=_as_str(row[1]),
            code=_as_str(row[2]),
            detected_at=_as_datetime(row[3]),
            reported_fact_id=None if row[4] is None else _as_int(row[4]),
            ingestion_run_id=None if row[5] is None else _as_uuid(row[5]),
            calculation_run_id=None if row[6] is None else _as_uuid(row[6]),
            details=_as_json_object(row[7]),
        )
        for row in rows
    ]
