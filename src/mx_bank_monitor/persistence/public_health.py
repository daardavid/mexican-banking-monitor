"""Load public health rows from PostgreSQL and export salud.json."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import psycopg

from mx_bank_monitor.domain.savings_rates import mexico_city_date
from mx_bank_monitor.ingestion.public_data import read_json_file, write_payload_atomic
from mx_bank_monitor.ingestion.public_health import (
    INDICATOR_CODES,
    METRIC_CODES,
    PublicHealthError,
    build_payload,
    mark_small_bases,
    merge_with_current,
    validate_health_payload,
)

type DatabaseConnection = psycopg.Connection[tuple[object, ...]]

_METRICS_SQL = (
    "select metric_code, institution_code, institution_label, period_end, "
    "metric_value, published_at from public.regulatory_bank_metrics_v1 "
    "where metric_code = any(%s) "
    "order by metric_code, institution_code, period_end"
)
_BASES_SQL = (
    "select metric_code, institution_code, period_end, inputs "
    "from public.regulatory_bank_metrics_v1 where metric_code = any(%s) "
    "order by metric_code, institution_code, period_end"
)
_OFFICIAL_SQL = (
    "select indicator_code, subject_code, subject_label, period_end, indicator_value, "
    "unit_code, verification_status, status_reason, category, sources, published_at "
    "from public.official_indicators_v1 where indicator_code = any(%s) "
    "order by indicator_code, subject_code, period_end"
)


class PublicHealthPersistenceError(RuntimeError):
    """The public health export could not read or write the database data safely."""


@dataclass(frozen=True, slots=True)
class ExportResult:
    payload: dict[str, Any]
    changes: list[dict[str, Any]]
    changed: bool


def _period_text(value: object) -> str:
    if isinstance(value, (date, datetime)):
        return value.isoformat()[:10]
    return str(value)


def load_health_rows(
    connection: DatabaseConnection,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read both public tables with the columns and types the builder expects.

    Metric rows already include ``base_chica`` from the small-base rule.
    """
    try:
        metric_rows: list[dict[str, Any]] = []
        with connection.cursor() as cursor:
            cursor.execute(_METRICS_SQL, (list(METRIC_CODES),))
            for row in cursor.fetchall():
                metric_rows.append(
                    {
                        "metric_code": str(row[0]),
                        "institution_code": str(row[1]),
                        "institution_label": row[2],
                        "period_end": _period_text(row[3]),
                        "metric_value": row[4],
                        "published_at": row[5],
                    }
                )
            latest: dict[tuple[str, str], str] = {}
            for raw in metric_rows:
                if raw["metric_code"] == "delinquency_ratio":
                    continue
                key = (str(raw["metric_code"]), str(raw["institution_code"]))
                latest[key] = max(latest.get(key, ""), str(raw["period_end"]))
            cursor.execute(_BASES_SQL, (list(METRIC_CODES),))
            base_rows: list[dict[str, Any]] = []
            for row in cursor.fetchall():
                metric_code = str(row[0])
                institution_code = str(row[1])
                period_end = _period_text(row[2])
                if (
                    metric_code == "delinquency_ratio"
                    or latest.get((metric_code, institution_code)) == period_end
                ):
                    base_rows.append(
                        {
                            "metric_code": metric_code,
                            "institution_code": institution_code,
                            "period_end": period_end,
                            "inputs": row[3],
                        }
                    )
        official_rows: list[dict[str, Any]] = []
        with connection.cursor() as cursor:
            cursor.execute(_OFFICIAL_SQL, (list(INDICATOR_CODES),))
            for row in cursor.fetchall():
                official_rows.append(
                    {
                        "indicator_code": str(row[0]),
                        "subject_code": str(row[1]),
                        "subject_label": row[2],
                        "period_end": _period_text(row[3]),
                        "indicator_value": row[4],
                        "unit_code": row[5],
                        "verification_status": row[6],
                        "status_reason": row[7],
                        "category": row[8],
                        "sources": row[9],
                        "published_at": row[10],
                    }
                )
    except psycopg.Error:
        raise PublicHealthPersistenceError(
            "database failure while reading public health rows"
        ) from None
    return mark_small_bases(metric_rows, base_rows), official_rows


def _recent_capital_ids(official_rows: Sequence[Mapping[str, Any]]) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {"banco": set(), "sofipo": set()}
    for kind, indicator_code, prefix in (
        ("banco", "bank_icap", ""),
        ("sofipo", "sofipo_nicap", "sofipo-"),
    ):
        periods = sorted(
            {
                str(row["period_end"])
                for row in official_rows
                if row.get("indicator_code") == indicator_code
            }
        )
        if not periods:
            continue
        top_two = set(periods[-2:])
        for row in official_rows:
            if row.get("indicator_code") != indicator_code:
                continue
            if str(row["period_end"]) not in top_two:
                continue
            code = str(row["subject_code"])
            if kind == "banco" and code == "banca_multiple_total":
                continue
            result[kind].add(f"{prefix}{code}")
    return result


def payloads_equal_except_generated(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    left_copy = {key: value for key, value in left.items() if key != "generado"}
    right_copy = {key: value for key, value in right.items() if key != "generado"}
    return left_copy == right_copy


def export_public_health(
    connection: DatabaseConnection,
    *,
    output: Path,
    current_path: Path | None = None,
    force: bool = False,
    today: date | None = None,
) -> ExportResult:
    if output.exists() and not force:
        raise PublicHealthError(f"output file exists (use --force to overwrite): {output}")
    current_payload: dict[str, Any] | None = None
    if current_path is not None:
        raw_current = read_json_file(current_path, label="current salud.json", enforce_size=True)
        current_payload = validate_health_payload(raw_current, label="current salud.json")

    metric_rows, official_rows = load_health_rows(connection)
    generated = mexico_city_date(datetime.now(UTC)) if today is None else today
    new_payload = build_payload(metric_rows, official_rows, generated_on=generated)
    validate_health_payload(new_payload, label="exported salud")
    changes: list[dict[str, Any]] = []
    if current_payload is not None:
        new_payload, changes = merge_with_current(
            new_payload,
            current_payload,
            recent_capital_ids=_recent_capital_ids(official_rows),
            detectado=generated,
        )
        validate_health_payload(new_payload, label="exported salud")
    unchanged = current_payload is not None and payloads_equal_except_generated(
        new_payload, current_payload
    )
    write_payload_atomic(output, new_payload)
    return ExportResult(payload=new_payload, changes=changes, changed=not unchanged)


__all__ = [
    "ExportResult",
    "PublicHealthPersistenceError",
    "export_public_health",
    "load_health_rows",
    "payloads_equal_except_generated",
]
