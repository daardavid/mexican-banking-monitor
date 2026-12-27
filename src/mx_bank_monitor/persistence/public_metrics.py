"""Atomic publication of the public metrics table (ADR 0015)."""

from __future__ import annotations

from dataclasses import dataclass

import psycopg
from psycopg import pq, sql

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

_COLUMNS = (
    "metric_code, institution_code, period_end, metric_observation_id, "
    "metric_definition_version, metric_label, methodology_description, institution_label, "
    "reporting_scope_code, reporting_scope_label, metric_value, output_unit_code, "
    "display_format, display_decimal_places, comparability, inputs, calculated_at"
)


def _columns_of(alias: str) -> str:
    return ", ".join(f"{alias}.{column.strip()}" for column in _COLUMNS.split(","))


class PublicMetricsError(RuntimeError):
    """The public table could not be published. Its message is safe for user-facing output."""


@dataclass(frozen=True, slots=True)
class PublicationReport:
    inserted: int
    removed: int
    unchanged: int


def _refresh_statistics(connection: DatabaseConnection) -> None:
    """Analyze the v1 tables, so PostgreSQL plans the publication with their real size.

    Autovacuum skips tables with only a few dozen changed rows, and it may not have reached the
    large ones right after a load. Without statistics each publication statement took over 30
    seconds locally with all the banks; with them, about 3.
    """
    with connection.transaction():
        tables = connection.execute(
            "select n.nspname, c.relname from pg_catalog.pg_class c "
            "join pg_catalog.pg_namespace n on n.oid = c.relnamespace "
            "where c.relkind = 'r' and n.nspname = any(%s) order by 1, 2",
            (["audit", "evidence", "metrics", "registry", "reported", "semantic"],),
        ).fetchall()
        for schema, table in tables:
            connection.execute(
                sql.SQL("analyze {}").format(sql.Identifier(str(schema), str(table)))
            )


def publish_bank_metrics(connection: DatabaseConnection) -> PublicationReport:
    """Make ``public.regulatory_bank_metrics_v1`` equal to the current publishable metrics.

    Everything is one transaction, so readers see the previous content or the new one. A row whose
    content did not change is kept with its publication time.
    """
    if connection.info.transaction_status != pq.TransactionStatus.IDLE:
        raise PublicMetricsError("publishing needs a connection without an open transaction")
    try:
        _refresh_statistics(connection)
        with connection.transaction():
            connection.execute("set transaction isolation level read committed")
            connection.execute("set local role service_role")
            # Definitions and reviews stay still while the content is read.
            connection.execute(
                "select pg_advisory_xact_lock_shared(hashtextextended('mbm.definitions', 0)), "
                "pg_advisory_xact_lock(hashtextextended('mbm.public_metrics', 0))"
            )
            # The view is expensive, so it is read once and both statements use that copy.
            connection.execute(
                "create temporary table publishable_metrics on commit drop as "
                f"select {_COLUMNS} from serving.publishable_bank_metrics_v2"
            )
            connection.execute("analyze publishable_metrics")
            removed = connection.execute(
                "delete from public.regulatory_bank_metrics_v1 published "
                "where not exists (select 1 from publishable_metrics p "
                "where p.metric_observation_id = published.metric_observation_id "
                f"and ({_columns_of('p')}) is not distinct from ({_columns_of('published')}))"
            ).rowcount
            inserted = connection.execute(
                f"insert into public.regulatory_bank_metrics_v1 ({_COLUMNS}) "
                f"select {_COLUMNS} from publishable_metrics p "
                "where not exists (select 1 from public.regulatory_bank_metrics_v1 published "
                "where published.metric_observation_id = p.metric_observation_id)"
            ).rowcount
            row = connection.execute(
                "select count(*) from public.regulatory_bank_metrics_v1"
            ).fetchone()
            assert row is not None and type(row[0]) is int
            return PublicationReport(inserted, removed, row[0] - inserted)
    except psycopg.Error as error:
        raise PublicMetricsError(
            f"database failure during publication (SQLSTATE {error.sqlstate or 'none'})"
        ) from None
