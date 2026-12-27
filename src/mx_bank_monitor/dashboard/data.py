"""Public metrics client and pure helpers for the Streamlit dashboard."""

from __future__ import annotations

import base64
import calendar
import csv
import io
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import (
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictInt,
    StrictStr,
    ValidationError,
)

from mx_bank_monitor.config.loader import ConfigValidationError, load_analytics_document
from mx_bank_monitor.config.models import (
    AlertDefinition,
    AnalyticsDocument,
    DefinitionLifecycle,
    DriverDefinition,
    DriverMetricSpec,
    LargestChangeAlertDefinition,
    MinimumAmountDefinition,
    MinimumAmountMetricSpec,
    PercentileDefinition,
    PercentileExtremeAlertDefinition,
    RankingDefinition,
    analytics_definition_hash,
)
from mx_bank_monitor.domain.alerts import (
    AlertEvaluationResult,
    AlertNotEvaluatedReason,
    AlertObservation,
    AlertRule,
    LargestChangeFacts,
    LargestChangeRule,
    MissingValueFacts,
    MissingValueRule,
    NotEvaluatedCheck,
    PercentileExtremeFacts,
    PercentileExtremeRule,
    TriggeredAlert,
    evaluate_alerts,
)
from mx_bank_monitor.domain.drivers import (
    DriverInputFact,
    DriverObservation,
    RatioDriverResult,
    calculate_ratio_input_effects,
)
from mx_bank_monitor.domain.metric_engine import round_half_even
from mx_bank_monitor.domain.percentiles import (
    HistoricalObservation,
    HistoricalPercentileResult,
    calculate_historical_percentile,
)
from mx_bank_monitor.domain.rankings import (
    ComparableRankingResult,
    RankingObservation,
    calculate_comparable_ranking,
)

PUBLIC_TABLE = "regulatory_bank_metrics_v1"
PUBLIC_METRIC_COLUMNS: tuple[str, ...] = (
    "metric_code",
    "institution_code",
    "period_end",
    "metric_observation_id",
    "metric_definition_version",
    "metric_label",
    "methodology_description",
    "institution_label",
    "reporting_scope_code",
    "reporting_scope_label",
    "metric_value",
    "output_unit_code",
    "display_format",
    "display_decimal_places",
    "comparability",
    "inputs",
    "calculated_at",
    "published_at",
)
REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_PAGE_SIZE = 1000
MAX_LOAD_ATTEMPTS = 3
# Enough digits for any numeric(38, 18) value, times 100, without a first rounding.
_DISPLAY_PRECISION = 60
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
MEXICO_CITY_TZ = ZoneInfo("America/Mexico_City")

_LOCAL_HTTP_HOSTS = frozenset({"localhost", "127.0.0.1"})
_PUBLISHABLE_PREFIX = "sb_publishable_"
_SECRET_PREFIX = "sb_secret_"
_BASE64URL_RE = re.compile(r"^[A-Za-z0-9_-]+={0,2}$")
_CONTENT_RANGE_RE = re.compile(r"^(?:items\s+)?(?:(\d+)-(\d+)|(\*))/(\d+)$")

_SPANISH_MONTHS: tuple[str, ...] = (
    "enero",
    "febrero",
    "marzo",
    "abril",
    "mayo",
    "junio",
    "julio",
    "agosto",
    "septiembre",
    "octubre",
    "noviembre",
    "diciembre",
)
_METRIC_LABELS_ES: Mapping[str, str] = {
    "loans_to_deposits": "Créditos / depósitos",
    "loans_market_share": "Participación en cartera de crédito",
    "deposits_market_share": "Participación en captación tradicional",
    "loans_yoy_growth": "Crecimiento anual de cartera",
    "deposits_yoy_growth": "Crecimiento anual de captación",
    "delinquency_ratio": "Índice de morosidad (IMOR)",
    "return_on_assets": "Rentabilidad sobre activos (ROA)",
    "return_on_equity": "Rentabilidad sobre capital (ROE)",
}
MARKET_SHARE_METRICS: frozenset[str] = frozenset(
    {
        "loans_market_share",
        "deposits_market_share",
    }
)
GROWTH_METRICS: frozenset[str] = frozenset(
    {
        "loans_yoy_growth",
        "deposits_yoy_growth",
    }
)
LOW_AMOUNT_TEXT_ES = "monto muy bajo para calcular"
# Only the dashboard gives this reason. The alert rules (versioned by their source) do not know it.
_LOW_AMOUNT_REASON = cast(AlertNotEvaluatedReason, "low_amount")
_LOW_AMOUNT_PREVIOUS_MONTH_REASON = cast(AlertNotEvaluatedReason, "low_amount_previous_month")
_REASONS_OF_AN_ABSENT_VALUE = frozenset(
    {"missing_value", "missing_previous_month", "no_other_bank_with_value"}
)
DEFAULT_ANALYTICS_PATH = Path(__file__).resolve().parents[3] / "config" / "analytics.yml"
RANKING_SCOPE_NOTE_ES = (
    "Este ordenamiento cubre solo a los bancos incluidos en el monitor y no al sistema "
    "completo; una posición más alta indica un valor mayor y no que un banco sea mejor."
)
RANKING_ROUNDED_DISPLAY_NOTE_ES = (
    "El orden usa valores exactos; posiciones distintas con el mismo valor mostrado no "
    "son empate y difieren en decimales posteriores."
)
ALERTS_NEUTRALITY_NOTE_ES = (
    "Una alerta señala un dato inusual para revisar y no constituye una opinión sobre el banco."
)
_ALERT_METRIC_PHRASES_ES: Mapping[str, str] = {
    "loans_to_deposits": "la relación créditos / depósitos",
    "loans_market_share": "la participación en cartera",
    "deposits_market_share": "la participación en captación",
    "loans_yoy_growth": "el crecimiento anual de cartera",
    "deposits_yoy_growth": "el crecimiento anual de captación",
    "delinquency_ratio": "el índice de morosidad",
    "return_on_assets": "la rentabilidad sobre activos",
    "return_on_equity": "la rentabilidad sobre capital",
}
_ALERT_LABELS_ES: Mapping[str, str] = {
    "historical_extreme": "Extremo histórico",
    "largest_monthly_change": "Mayor cambio mensual",
    "missing_value": "Dato faltante",
}
_ALERT_REASON_LABELS_ES: Mapping[str, str] = {
    "missing_value": "Sin dato publicado en este mes",
    "missing_previous_month": "Sin dato publicado en el mes anterior",
    "not_comparable": "Comparabilidad no permitida para la regla",
    "mixed_definition_version": "Versión distinta de definición del indicador",
    "not_enough_history": "Historia insuficiente en la ventana",
    "no_other_bank_with_value": "Ningún otro banco cubierto tiene dato comparable en este mes",
    "low_amount": "Monto muy bajo para calcular",
    "low_amount_previous_month": "Monto muy bajo para calcular en el mes anterior",
}
_INSTITUTION_LABELS_ES: Mapping[str, str] = {
    "banca_multiple_total": "Total Banca Múltiple",
}
_SCOPE_LABELS_ES: Mapping[str, str] = {
    "individual_legal_entity": "Banco individual",
}
_CONCEPT_LABELS_ES: Mapping[str, str] = {
    "gross_loans": "Cartera de crédito bruta",
    "traditional_deposits": "Captación tradicional",
    "loans_stages_1_2": "Cartera en etapas 1 y 2",
    "loans_stage_3": "Cartera en etapa 3",
    "net_income_ytd": "Resultado neto acumulado del año",
    "total_assets": "Activo total",
    "shareholders_equity": "Capital contable",
}
_COMPARABILITY_LABELS_ES: Mapping[str, str] = {
    "EXACT": "Exacta",
    "HARMONIZED": "Armonizada",
    "PROXY": "Aproximada",
}
_ACCEPTED_BY_LABELS_ES: Mapping[str, str] = {
    "HUMAN": "Persona",
    "SYSTEM_POLICY": "Regla automática",
}


class DashboardDataError(RuntimeError):
    """Safe error raised when published metrics cannot be loaded or validated."""


def _parse_exact_decimal(value: object) -> Decimal:
    if isinstance(value, (bool, float)):
        raise ValueError("financial values must be exact decimals, not floats or booleans")
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, (int, str)):
        try:
            result = Decimal(value)
        except InvalidOperation as error:
            raise ValueError("invalid decimal value") from error
    else:
        raise ValueError("invalid decimal value")
    if not result.is_finite():
        raise ValueError("financial values must be finite")
    return result


def _parse_strict_date(value: object) -> date:
    if isinstance(value, datetime):
        raise ValueError("expected a calendar date, not a datetime")
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        return date.fromisoformat(value)
    raise ValueError("invalid date value")


ExactDecimal = Annotated[Decimal, BeforeValidator(_parse_exact_decimal)]
StrictDate = Annotated[date, BeforeValidator(_parse_strict_date)]
NonEmptyStr = Annotated[StrictStr, Field(min_length=1)]
PositiveInt = Annotated[StrictInt, Field(ge=1)]
DecimalPlaces = Annotated[StrictInt, Field(ge=0, le=18)]
ComparabilityKind = Literal["EXACT", "HARMONIZED", "PROXY"]
AcceptedByKind = Literal["HUMAN", "SYSTEM_POLICY"]


class MetricInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    role: NonEmptyStr
    concept_code: NonEmptyStr
    institution_code: NonEmptyStr | None = None
    period_end: StrictDate | None = None
    value: ExactDecimal
    unit_code: NonEmptyStr
    comparability: ComparabilityKind
    mapping_version: PositiveInt
    reported_fact_id: PositiveInt
    accepted_by: AcceptedByKind
    accepted_at: AwareDatetime
    registration_code: NonEmptyStr
    source_concept_code: NonEmptyStr
    source_code: NonEmptyStr
    source_url: NonEmptyStr
    source_sha256: NonEmptyStr
    source_first_observed_at: AwareDatetime
    source_locator: dict[str, Any]


class PublishedMetric(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    metric_code: NonEmptyStr
    institution_code: NonEmptyStr
    period_end: StrictDate
    metric_observation_id: PositiveInt
    metric_definition_version: PositiveInt
    metric_label: NonEmptyStr
    methodology_description: NonEmptyStr
    institution_label: NonEmptyStr
    reporting_scope_code: NonEmptyStr
    reporting_scope_label: NonEmptyStr
    metric_value: ExactDecimal
    output_unit_code: NonEmptyStr
    display_format: NonEmptyStr
    display_decimal_places: DecimalPlaces
    comparability: ComparabilityKind
    inputs: tuple[MetricInput, ...]
    calculated_at: AwareDatetime
    published_at: AwareDatetime


@dataclass(frozen=True, slots=True)
class InstitutionSummary:
    institution_code: str
    institution_label: str


@dataclass(frozen=True, slots=True)
class SeriesPoint:
    period_end: date
    value: Decimal | None
    metric: PublishedMetric | None


@dataclass(frozen=True, slots=True)
class LoadedAnalyticsConfig:
    document: AnalyticsDocument | None
    error_message: str | None


@dataclass(frozen=True, slots=True)
class _ContentRange:
    start: int | None
    end: int | None
    total: int


def _has_unsafe_chars(value: str) -> bool:
    return any(not 32 < ord(ch) < 127 for ch in value)


def _decode_jwt_role(token: str) -> str | None:
    parts = token.split(".")
    if len(parts) != 3 or not all(parts) or not _BASE64URL_RE.fullmatch(parts[1]):
        return None
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    role = payload.get("role")
    return role if isinstance(role, str) else None


def require_publishable_key(key: str) -> str:
    """Allow only a Supabase publishable key or a legacy anon JWT."""
    if not key or _has_unsafe_chars(key):
        raise DashboardDataError("Supabase publishable key is missing or malformed.")
    if key.startswith(_SECRET_PREFIX):
        raise DashboardDataError("Supabase secret keys are not allowed in the dashboard.")
    if key.startswith(_PUBLISHABLE_PREFIX):
        if len(key) == len(_PUBLISHABLE_PREFIX):
            raise DashboardDataError("Supabase publishable key is malformed.")
        return key
    role = _decode_jwt_role(key)
    if role == "service_role":
        raise DashboardDataError("Supabase service_role keys are not allowed in the dashboard.")
    if role == "anon":
        return key
    raise DashboardDataError("Only a Supabase publishable or anon key is allowed.")


def validate_supabase_url(base_url: str) -> str:
    """Require https, or http only on localhost or 127.0.0.1."""
    cleaned = base_url.strip()
    if not cleaned or _has_unsafe_chars(cleaned):
        raise DashboardDataError("Supabase URL is missing or malformed.")
    try:
        parsed = urlsplit(cleaned)
        hostname = (parsed.hostname or "").lower()
        _ = parsed.port
    except ValueError:
        raise DashboardDataError("Supabase URL is malformed.") from None
    if parsed.username is not None or parsed.password is not None:
        raise DashboardDataError("Supabase URL must not contain credentials.")
    if parsed.query or parsed.fragment:
        raise DashboardDataError("Supabase URL must not contain query or fragment components.")
    scheme = parsed.scheme.lower()
    if not hostname:
        raise DashboardDataError("Supabase URL is missing a hostname.")
    if scheme == "https" or (scheme == "http" and hostname in _LOCAL_HTTP_HOSTS):
        return cleaned.rstrip("/")
    raise DashboardDataError("Supabase URL must use https, or http on localhost/127.0.0.1.")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant not allowed: {token}")


def _parse_content_range(header: str | None) -> _ContentRange:
    if not header:
        raise DashboardDataError("Published metrics response is missing Content-Range.")
    match = _CONTENT_RANGE_RE.fullmatch(header.strip())
    if match is None:
        raise DashboardDataError("Published metrics response has invalid Content-Range.")
    start_str = match.group(1)
    end_str = match.group(2)
    star = match.group(3)
    total_str = match.group(4)
    if total_str is None:
        raise DashboardDataError("Published metrics response has invalid Content-Range.")
    total = int(total_str)
    if star is not None:
        return _ContentRange(start=None, end=None, total=total)
    if start_str is None or end_str is None:
        raise DashboardDataError("Published metrics response has invalid Content-Range.")
    start = int(start_str)
    end = int(end_str)
    if start > end or end >= total:
        raise DashboardDataError("Published metrics response has inconsistent Content-Range.")
    return _ContentRange(start=start, end=end, total=total)


def _fetch_page(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    *,
    limit: int,
    offset: int,
) -> tuple[list[PublishedMetric], _ContentRange] | None:
    """Read one page; return None when the table shrank below this offset."""
    params = {
        "select": ",".join(PUBLIC_METRIC_COLUMNS),
        "order": "metric_code,institution_code,period_end",
        "limit": str(limit),
        "offset": str(offset),
    }
    headers = {
        "apikey": publishable_key,
        "Prefer": "count=exact",
        "Accept": "application/json",
    }
    try:
        response = client.get(
            endpoint,
            params=params,
            headers=headers,
            follow_redirects=False,
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise DashboardDataError("Network error while loading published metrics.") from None

    if response.status_code == 416 and offset > 0:
        return None
    if 300 <= response.status_code < 400:
        raise DashboardDataError("Unexpected redirect while loading published metrics.")
    if response.status_code not in (200, 206):
        raise DashboardDataError(
            f"Published metrics request failed with HTTP {response.status_code}."
        )

    content_range = _parse_content_range(response.headers.get("content-range"))
    try:
        payload = json.loads(
            response.text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, TypeError):
        raise DashboardDataError("Published metrics response contained invalid JSON.") from None

    if not isinstance(payload, list):
        raise DashboardDataError("Published metrics response must be a JSON array.")

    rows: list[PublishedMetric] = []
    for item in payload:
        if not isinstance(item, dict):
            raise DashboardDataError("Published metrics response contained a malformed row.")
        try:
            rows.append(PublishedMetric.model_validate(item))
        except (ValidationError, ValueError, TypeError):
            raise DashboardDataError("Published metrics row failed validation.") from None

    return rows, content_range


def _load_snapshot_once(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    *,
    page_size: int,
) -> tuple[tuple[PublishedMetric, ...], int] | None:
    """Read all pages; return rows and page count, or None if the table changed mid-read."""
    collected: list[PublishedMetric] = []
    seen_keys: set[tuple[str, str, date]] = set()
    expected_total: int | None = None
    offset = 0
    pages = 0

    while True:
        page = _fetch_page(
            client,
            endpoint,
            publishable_key,
            limit=page_size,
            offset=offset,
        )
        if page is None:
            return None
        page_rows, content_range = page
        pages += 1
        if expected_total is None:
            expected_total = content_range.total
        elif content_range.total != expected_total:
            return None

        if content_range.start is None:
            if page_rows:
                raise DashboardDataError("Published metrics range disagreed with row count.")
            if expected_total == 0 and offset == 0:
                return (), pages
            raise DashboardDataError("Published metrics paging ended before reaching total.")

        assert content_range.end is not None
        expected_page_len = content_range.end - content_range.start + 1
        if content_range.start != offset or len(page_rows) != expected_page_len:
            raise DashboardDataError("Published metrics range disagreed with returned rows.")

        for row in page_rows:
            key = (row.metric_code, row.institution_code, row.period_end)
            if key in seen_keys:
                return None
            seen_keys.add(key)
            collected.append(row)

        if len(collected) > expected_total:
            raise DashboardDataError("Published metrics returned more rows than Content-Range.")
        if len(collected) == expected_total:
            return tuple(collected), pages

        offset += len(page_rows)


def load_published_metrics(
    client: httpx.Client,
    base_url: str,
    publishable_key: str,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[PublishedMetric, ...]:
    """Load every row from public.regulatory_bank_metrics_v1 through Supabase REST."""
    if type(page_size) is not int or page_size < 1:
        raise DashboardDataError("Page size must be a positive integer.")
    validated_url = validate_supabase_url(base_url)
    validated_key = require_publishable_key(publishable_key)
    endpoint = f"{validated_url}/rest/v1/{PUBLIC_TABLE}"

    previous: tuple[PublishedMetric, ...] | None = None
    for _ in range(MAX_LOAD_ATTEMPTS):
        snapshot = _load_snapshot_once(
            client,
            endpoint,
            validated_key,
            page_size=page_size,
        )
        if snapshot is None:
            previous = None
            continue
        rows, pages = snapshot
        # One page is one query. Several pages can mix two states of the table with the same
        # total, so they count only when two reads in a row are identical.
        if pages == 1 or rows == previous:
            return rows
        previous = rows

    raise DashboardDataError("Published metrics changed repeatedly during loading.")


def with_unique_labels(rows: Sequence[PublishedMetric]) -> tuple[PublishedMetric, ...]:
    """Add the code to any bank label that more than one bank uses."""
    codes_by_label: dict[str, set[str]] = {}
    for row in rows:
        codes_by_label.setdefault(row.institution_label, set()).add(row.institution_code)
    return tuple(
        row.model_copy(
            update={"institution_label": f"{row.institution_label} ({row.institution_code})"}
        )
        if len(codes_by_label[row.institution_label]) > 1
        else row
        for row in rows
    )


def metric_codes(rows: Sequence[PublishedMetric]) -> tuple[str, ...]:
    return tuple(sorted({row.metric_code for row in rows}))


def rows_for_metric(
    rows: Sequence[PublishedMetric],
    metric_code: str,
) -> tuple[PublishedMetric, ...]:
    return tuple(row for row in rows if row.metric_code == metric_code)


def available_months(rows: Sequence[PublishedMetric]) -> tuple[date, ...]:
    return tuple(sorted({row.period_end for row in rows}, reverse=True))


def latest_month(rows: Sequence[PublishedMetric]) -> date | None:
    return max((row.period_end for row in rows), default=None)


def rows_for_month(
    rows: Sequence[PublishedMetric],
    period_end: date,
) -> tuple[PublishedMetric, ...]:
    matched = [row for row in rows if row.period_end == period_end]
    matched.sort(
        key=lambda row: (-row.metric_value, row.institution_label.casefold(), row.institution_code)
    )
    return tuple(matched)


def _filter_metric(
    rows: Sequence[PublishedMetric],
    metric_code: str | None,
) -> tuple[PublishedMetric, ...]:
    return rows_for_metric(rows, metric_code) if metric_code is not None else tuple(rows)


def institutions_for_metric(
    rows: Sequence[PublishedMetric],
    *,
    metric_code: str | None = None,
) -> tuple[InstitutionSummary, ...]:
    scoped = _filter_metric(rows, metric_code)
    latest_by_code: dict[str, PublishedMetric] = {}
    for row in scoped:
        prior = latest_by_code.get(row.institution_code)
        if prior is None or row.period_end >= prior.period_end:
            latest_by_code[row.institution_code] = row
    summaries = [
        InstitutionSummary(
            institution_code=code,
            institution_label=item.institution_label,
        )
        for code, item in latest_by_code.items()
    ]
    summaries.sort(key=lambda item: (item.institution_label.casefold(), item.institution_code))
    return tuple(summaries)


def missing_institutions_for_month(
    rows: Sequence[PublishedMetric],
    period_end: date,
    *,
    metric_code: str | None = None,
) -> tuple[InstitutionSummary, ...]:
    """Return covered banks without the metric. A bank with any published metric is covered."""
    scoped = _filter_metric(rows, metric_code)
    present = {row.institution_code for row in scoped if row.period_end == period_end}
    return tuple(
        bank for bank in institutions_for_metric(rows) if bank.institution_code not in present
    )


def _month_end(year: int, month: int) -> date:
    return date(year, month, calendar.monthrange(year, month)[1])


def _iter_month_ends(first_month: date, last_month: date) -> tuple[date, ...]:
    months: list[date] = []
    year, month = first_month.year, first_month.month
    while (year, month) <= (last_month.year, last_month.month):
        months.append(_month_end(year, month))
        if month == 12:
            year += 1
            month = 1
        else:
            month += 1
    return tuple(months)


def institution_series(
    rows: Sequence[PublishedMetric],
    institution_code: str,
    *,
    metric_code: str | None = None,
) -> tuple[SeriesPoint, ...]:
    """Build monthly series with None gaps from the bank's first month to the metric's latest."""
    scoped = _filter_metric(rows, metric_code)
    metric_latest = latest_month(scoped)
    if metric_latest is None:
        return ()
    by_year_month: dict[tuple[int, int], PublishedMetric] = {
        (row.period_end.year, row.period_end.month): row
        for row in scoped
        if row.institution_code == institution_code
    }
    if not by_year_month:
        return ()
    first_date = min(row.period_end for row in by_year_month.values())
    points: list[SeriesPoint] = []
    for month_end in _iter_month_ends(first_date, metric_latest):
        found = by_year_month.get((month_end.year, month_end.month))
        if found is None:
            points.append(SeriesPoint(period_end=month_end, value=None, metric=None))
        else:
            points.append(
                SeriesPoint(
                    period_end=found.period_end,
                    value=found.metric_value,
                    metric=found,
                )
            )
    return tuple(points)


def format_month_es(period_end: date) -> str:
    return f"{_SPANISH_MONTHS[period_end.month - 1]} {period_end.year}"


def display_metric_label(metric_code: str, fallback_label: str) -> str:
    return _METRIC_LABELS_ES.get(metric_code, fallback_label)


def display_scope_label(scope_code: str, fallback_label: str) -> str:
    return _SCOPE_LABELS_ES.get(scope_code, fallback_label)


def display_concept_label(concept_code: str) -> str:
    return _CONCEPT_LABELS_ES.get(concept_code, concept_code)


def display_institution_label(institution_code: str) -> str:
    return _INSTITUTION_LABELS_ES.get(institution_code, institution_code)


def display_comparability_label(comparability: str) -> str:
    return _COMPARABILITY_LABELS_ES.get(comparability, comparability)


def display_accepted_by_label(accepted_by: str) -> str:
    return _ACCEPTED_BY_LABELS_ES.get(accepted_by, accepted_by)


def metric_display_decimal(
    value: Decimal,
    display_format: str,
    decimal_places: int,
) -> Decimal:
    with localcontext() as context:
        context.prec = _DISPLAY_PRECISION
        scaled = value * Decimal("100") if display_format == "percent" else value
        quantizer = Decimal(1).scaleb(-decimal_places)
        rounded = scaled.quantize(quantizer, rounding=ROUND_HALF_EVEN)
        return Decimal(0).quantize(quantizer) if rounded == 0 else rounded


def format_metric_value(row: PublishedMetric) -> str:
    rounded = metric_display_decimal(
        row.metric_value,
        row.display_format,
        row.display_decimal_places,
    )
    rendered = f"{rounded:,.{row.display_decimal_places}f}"
    return f"{rendered}%" if row.display_format == "percent" else rendered


def market_share_coverage_sentence(
    metric_code: str,
    month_rows: Sequence[PublishedMetric],
    missing_banks: Sequence[InstitutionSummary],
) -> str | None:
    """Summarize covered banks' combined system share for one month when none is missing."""
    if metric_code not in MARKET_SHARE_METRICS:
        return None
    if missing_banks or not month_rows:
        return (
            "No se muestra la participación conjunta del sistema porque falta al menos "
            "un banco cubierto en este mes."
        )
    if any(row.comparability == "PROXY" for row in month_rows):
        return "No se muestra la participación conjunta porque algún valor es solo aproximado."
    total = sum((row.metric_value for row in month_rows), Decimal(0))
    sample = month_rows[0]
    rounded = metric_display_decimal(
        total,
        sample.display_format,
        sample.display_decimal_places,
    )
    rendered = f"{rounded:,.{sample.display_decimal_places}f}"
    suffix = "%" if sample.display_format == "percent" else ""
    return (
        f"Los bancos cubiertos concentran en conjunto el {rendered}{suffix} "
        "del sistema en este mes."
    )


def growth_nominal_note(metric_code: str) -> str | None:
    if metric_code not in GROWTH_METRICS:
        return None
    return (
        "Crecimiento nominal en pesos respecto al mismo mes del año anterior "
        "(sin ajuste por inflación)."
    )


def load_analytics_config(path: Path = DEFAULT_ANALYTICS_PATH) -> LoadedAnalyticsConfig:
    """Load analytics.yml for the dashboard without crashing if missing or invalid."""
    try:
        return LoadedAnalyticsConfig(document=load_analytics_document(path), error_message=None)
    except ConfigValidationError:
        return LoadedAnalyticsConfig(
            document=None,
            error_message=(
                "No se pudo cargar la configuración de las alertas del mes, del ranking "
                "comparable ni del percentil histórico; el monto mínimo para calcular "
                "indicadores no se aplicó y el resto del tablero sigue disponible."
            ),
        )


def minimum_amount_for_metric(
    document: AnalyticsDocument,
    metric_code: str,
) -> tuple[MinimumAmountDefinition, MinimumAmountMetricSpec] | None:
    for definition in document.minimum_amounts:
        if definition.lifecycle is not DefinitionLifecycle.ACTIVE:
            continue
        for spec in definition.metrics:
            if spec.metric_code == metric_code:
                return definition, spec
    return None


def split_low_amounts(
    rows: Sequence[PublishedMetric],
    document: AnalyticsDocument,
) -> tuple[tuple[PublishedMetric, ...], tuple[PublishedMetric, ...]]:
    """Split rows into visible and hidden by the configured minimum base amount."""
    visible: list[PublishedMetric] = []
    hidden: list[PublishedMetric] = []
    for row in rows:
        resolved = minimum_amount_for_metric(document, row.metric_code)
        if resolved is None:
            visible.append(row)
            continue
        definition, spec = resolved
        base_inputs: dict[str, MetricInput] = {}
        for item in row.inputs:
            if item.role not in spec.base_roles:
                continue
            if item.role in base_inputs:
                raise DashboardDataError(
                    f"Duplicate base role {item.role} for {row.metric_code} "
                    f"of {row.institution_code} in {row.period_end.isoformat()}."
                )
            base_inputs[item.role] = item
        for role in spec.base_roles:
            if role not in base_inputs:
                raise DashboardDataError(
                    f"Missing base role {role} for {row.metric_code} "
                    f"of {row.institution_code} in {row.period_end.isoformat()}."
                )
        with localcontext() as context:
            context.prec = _DISPLAY_PRECISION
            total = sum(
                (base_inputs[role].value for role in spec.base_roles),
                Decimal(0),
            )
            threshold = definition.minimum_amount * spec.base_divisor
        for role in spec.base_roles:
            if base_inputs[role].unit_code != definition.unit_code:
                raise DashboardDataError(
                    f"Base role {role} of {row.metric_code} for {row.institution_code} "
                    f"in {row.period_end.isoformat()} must use {definition.unit_code}."
                )
        if total < threshold:
            hidden.append(row)
        else:
            visible.append(row)
    return tuple(visible), tuple(hidden)


def format_minimum_amount_note_es(
    document: AnalyticsDocument,
    metric_code: str,
) -> str | None:
    resolved = minimum_amount_for_metric(document, metric_code)
    if resolved is None:
        return None
    definition, _ = resolved
    amount = definition.minimum_amount
    millions = Decimal("1000000")
    if amount % millions == 0:
        amount_text = f"{format((amount / millions).normalize(), 'f')} millones de pesos"
    else:
        amount_text = f"{format(amount, ',f')} pesos"
    return (
        "No se muestra el indicador de un banco cuando el monto entre el que se divide "
        f"es menor a {amount_text}. Regla `{definition.code}` "
        f"v{definition.definition_version} ({analytics_definition_hash(definition)[:12]})."
    )


def percentile_definition_for_metric(
    document: AnalyticsDocument,
    metric_code: str,
) -> PercentileDefinition | None:
    for item in document.percentiles:
        if item.lifecycle is DefinitionLifecycle.ACTIVE and metric_code in item.metric_codes:
            return item
    return None


def ranking_definition_for_metric(
    document: AnalyticsDocument,
    metric_code: str,
) -> RankingDefinition | None:
    for item in document.rankings:
        if item.lifecycle is DefinitionLifecycle.ACTIVE and metric_code in item.metric_codes:
            return item
    return None


def active_alert_definitions(document: AnalyticsDocument) -> tuple[AlertDefinition, ...]:
    return tuple(
        sorted(
            (item for item in document.alerts if item.lifecycle is DefinitionLifecycle.ACTIVE),
            key=lambda item: item.code,
        )
    )


def active_driver_definitions(document: AnalyticsDocument) -> tuple[DriverDefinition, ...]:
    return tuple(
        sorted(
            (item for item in document.drivers if item.lifecycle is DefinitionLifecycle.ACTIVE),
            key=lambda item: item.code,
        )
    )


def driver_spec_for_metric(
    document: AnalyticsDocument,
    metric_code: str,
) -> tuple[DriverDefinition, DriverMetricSpec] | None:
    for driver_def in active_driver_definitions(document):
        for spec in driver_def.metrics:
            if spec.metric_code == metric_code:
                return driver_def, spec
    return None


def _build_alert_rules(document: AnalyticsDocument) -> tuple[AlertRule, ...]:
    percentiles_by_key = {
        (item.code, item.definition_version): item for item in document.percentiles
    }
    rules: list[AlertRule] = []
    for definition in active_alert_definitions(document):
        allowed = frozenset(item.value for item in definition.comparability)
        if isinstance(definition, PercentileExtremeAlertDefinition):
            percentile = percentiles_by_key[
                (definition.percentile_code, definition.percentile_definition_version)
            ]
            rules.append(
                PercentileExtremeRule(
                    code=definition.code,
                    definition_version=definition.definition_version,
                    metric_codes=definition.metric_codes,
                    allowed_comparabilities=allowed,
                    window_months=percentile.window_months,
                    minimum_observations=percentile.minimum_observations,
                    low=Decimal(definition.low),
                    high=Decimal(definition.high),
                )
            )
        elif isinstance(definition, LargestChangeAlertDefinition):
            rules.append(
                LargestChangeRule(
                    code=definition.code,
                    definition_version=definition.definition_version,
                    metric_codes=definition.metric_codes,
                    allowed_comparabilities=allowed,
                    window_months=definition.window_months,
                    minimum_changes=definition.minimum_changes,
                )
            )
        else:
            rules.append(
                MissingValueRule(
                    code=definition.code,
                    definition_version=definition.definition_version,
                    metric_codes=definition.metric_codes,
                    allowed_comparabilities=allowed,
                )
            )
    return tuple(rules)


def _bank_metric_keys(
    rows: Sequence[PublishedMetric],
    period_end: date,
) -> frozenset[tuple[str, str]]:
    return frozenset(
        (row.metric_code, row.institution_code) for row in rows if row.period_end == period_end
    )


def month_alerts(
    rows: Sequence[PublishedMetric],
    period_end: date,
    document: AnalyticsDocument,
    hidden: Sequence[PublishedMetric] = (),
) -> AlertEvaluationResult:
    """Evaluate all active alert rules for one month over all published metrics and banks."""
    covered = tuple(
        bank.institution_code for bank in institutions_for_metric((*rows, *hidden))
    )
    observations = tuple(
        AlertObservation(
            metric_code=row.metric_code,
            institution_code=row.institution_code,
            period_end=row.period_end,
            metric_value=row.metric_value,
            comparability=row.comparability,
            metric_definition_version=row.metric_definition_version,
            metric_observation_id=row.metric_observation_id,
        )
        for row in rows
    )
    result = evaluate_alerts(
        observations,
        period_end,
        _build_alert_rules(document),
        covered_institutions=covered,
    )
    previous_month_end = period_end.replace(day=1) - timedelta(days=1)
    hidden_now = _bank_metric_keys(hidden, period_end)
    hidden_before = _bank_metric_keys(hidden, previous_month_end)
    if not hidden_now and not hidden_before:
        return result
    alerts: list[TriggeredAlert] = []
    not_evaluated = list(result.not_evaluated)
    evaluated_checks = result.evaluated_checks
    for alert in result.alerts:
        if (
            isinstance(alert.facts, MissingValueFacts)
            and (alert.metric_code, alert.institution_code) in hidden_now
        ):
            not_evaluated.append(
                NotEvaluatedCheck(
                    alert_code=alert.alert_code,
                    definition_version=alert.definition_version,
                    metric_code=alert.metric_code,
                    institution_code=alert.institution_code,
                    period_end=alert.period_end,
                    reason=_LOW_AMOUNT_REASON,
                )
            )
            evaluated_checks -= 1
        else:
            alerts.append(alert)
    adjusted: list[NotEvaluatedCheck] = []
    for item in not_evaluated:
        key = (item.metric_code, item.institution_code)
        if key in hidden_now and item.reason in _REASONS_OF_AN_ABSENT_VALUE:
            adjusted.append(replace(item, reason=_LOW_AMOUNT_REASON))
        elif key in hidden_before and item.reason == "missing_previous_month":
            adjusted.append(replace(item, reason=_LOW_AMOUNT_PREVIOUS_MONTH_REASON))
        else:
            adjusted.append(item)
    adjusted.sort(key=lambda item: (item.alert_code, item.metric_code, item.institution_code))
    return AlertEvaluationResult(
        period_end=result.period_end,
        alerts=tuple(alerts),
        not_evaluated=tuple(adjusted),
        evaluated_checks=evaluated_checks,
        total_checks=result.total_checks,
    )


def alert_ratio_driver(
    rows: Sequence[PublishedMetric],
    alert: TriggeredAlert,
    document: AnalyticsDocument,
) -> RatioDriverResult | None:
    """Calculate the midpoint input driver for one triggered alert when defined."""
    if isinstance(alert.facts, MissingValueFacts):
        return None
    resolved = driver_spec_for_metric(document, alert.metric_code)
    if resolved is None:
        return None
    driver_def, spec = resolved
    observations = tuple(
        DriverObservation(
            period_end=row.period_end,
            metric_value=row.metric_value,
            comparability=row.comparability,
            metric_definition_version=row.metric_definition_version,
            metric_observation_id=row.metric_observation_id,
            inputs=tuple(
                DriverInputFact(
                    role=inp.role,
                    concept_code=inp.concept_code,
                    value=inp.value,
                    institution_code=inp.institution_code,
                    period_end=inp.period_end,
                )
                for inp in row.inputs
            ),
        )
        for row in rows
        if row.metric_code == alert.metric_code
        and row.institution_code == alert.institution_code
    )
    return calculate_ratio_input_effects(
        observations,
        alert.period_end,
        numerator_role=spec.numerator_role,
        denominator_role=spec.denominator_role,
        constant_offset=spec.constant_offset,
        allowed_comparabilities=frozenset(item.value for item in driver_def.comparability),
    )


def format_alert_metric_phrase_es(metric_code: str, fallback_label: str) -> str:
    return _ALERT_METRIC_PHRASES_ES.get(
        metric_code, display_metric_label(metric_code, fallback_label).lower()
    )


def _direction_es(change: Decimal | Fraction) -> str:
    if change == 0:
        return "no cambió"
    return "subió" if change > 0 else "bajó"


def _format_signed_fraction_change(
    value: Fraction,
    display_format: str,
    decimal_places: int,
) -> str:
    scaled = value * 100 if display_format == "percent" else value
    rounded = round_half_even(scaled, decimal_places)
    rendered = f"{rounded:,.{decimal_places}f}"
    return f"+{rendered}" if rounded > 0 else rendered


def _format_change_magnitude_es(
    value: Decimal,
    display_format: str,
    decimal_places: int,
) -> str:
    rounded = metric_display_decimal(value.copy_abs(), display_format, decimal_places)
    rendered = f"{rounded:,.{decimal_places}f}"
    return f"{rendered} puntos porcentuales" if display_format == "percent" else rendered


def _driver_part_label_es(
    fact: DriverInputFact,
    *,
    metric_institution_code: str,
    observation_period: date,
) -> str:
    short_concepts = {
        "gross_loans": "la cartera",
        "traditional_deposits": "la captación",
    }
    if fact.institution_code is not None and fact.institution_code != metric_institution_code:
        if fact.institution_code == "banca_multiple_total":
            return "el total del sistema"
        return display_institution_label(fact.institution_code)
    base_label = short_concepts.get(
        fact.concept_code, display_concept_label(fact.concept_code).lower()
    )
    if fact.role == "base" or (
        fact.period_end is not None and fact.period_end != observation_period
    ):
        if fact.concept_code in short_concepts:
            return f"{base_label} del año anterior"
        return f"{base_label} del mes base"
    if fact.role == "current":
        if fact.concept_code in short_concepts:
            return f"{base_label} del mes"
        return f"{base_label} actual"
    if fact.concept_code in short_concepts:
        return f"{base_label} del banco"
    return base_label


def format_alert_sentence_es(
    alert: TriggeredAlert,
    *,
    bank_label: str,
    metric_fallback_label: str,
    display_format: str = "percent",
    display_decimal_places: int = 2,
) -> str:
    metric_phrase = format_alert_metric_phrase_es(alert.metric_code, metric_fallback_label)
    facts = alert.facts
    if isinstance(facts, PercentileExtremeFacts):
        bound_text = (
            f"igual o superior al umbral de {facts.high}"
            if facts.side == "high"
            else f"igual o inferior al umbral de {facts.low}"
        )
        return (
            f"{bank_label}: {metric_phrase} se ubicó en el percentil histórico "
            f"{facts.percentile:.1f} ({facts.observations_used} de {facts.window_months} meses), "
            f"{bound_text}."
        )
    if isinstance(facts, LargestChangeFacts):
        direction = _direction_es(facts.change)
        magnitude = _format_change_magnitude_es(
            facts.change, display_format, display_decimal_places
        )
        return (
            f"{bank_label}: {metric_phrase} {direction} {magnitude}, "
            f"su mayor cambio mensual entre {facts.earlier_changes_count + 1} comparables "
            f"(ventana de {facts.window_months} meses)."
        )
    return (
        f"{bank_label}: no tiene dato publicado de {metric_phrase} en "
        f"{format_month_es(alert.period_end)}, después de haber tenido dato en "
        f"{format_month_es(facts.last_period_end)}."
    )


_DRIVER_UNAVAILABLE_ES: Mapping[str, str] = MappingProxyType(
    {
        "missing_current_month": "falta el dato del mes",
        "missing_previous_month": "falta el dato del mes anterior",
        "not_comparable": "los dos meses no son comparables",
        "mixed_definition_version": "la definición del indicador cambió entre los dos meses",
    }
)


def format_driver_sentence_es(
    driver: RatioDriverResult,
    *,
    metric_institution_code: str,
    display_format: str = "percent",
    display_decimal_places: int = 2,
) -> str:
    """Say how the month changed, how each input moved, and the effect of each on the change."""
    if (
        driver.numerator_effect is None
        or driver.denominator_effect is None
        or driver.total_change is None
        or driver.previous_numerator is None
        or driver.previous_denominator is None
        or driver.current_numerator is None
        or driver.current_denominator is None
    ):
        reason = _DRIVER_UNAVAILABLE_ES.get(driver.reason or "", "sin insumos suficientes")
        return f"El cambio del mes no se puede descomponer: {reason}."
    num_text = _format_signed_fraction_change(
        driver.numerator_effect, display_format, display_decimal_places
    )
    den_text = _format_signed_fraction_change(
        driver.denominator_effect, display_format, display_decimal_places
    )
    unit = " puntos porcentuales" if display_format == "percent" else ""
    num_label = _driver_part_label_es(
        driver.current_numerator,
        metric_institution_code=metric_institution_code,
        observation_period=driver.current_period,
    )
    den_label = _driver_part_label_es(
        driver.current_denominator,
        metric_institution_code=metric_institution_code,
        observation_period=driver.current_period,
    )
    total = _format_signed_fraction_change(
        abs(driver.total_change), display_format, display_decimal_places
    ).removeprefix("+")
    moved = _direction_es(driver.total_change)
    total_text = f"{moved} {total}{unit}" if driver.total_change != 0 else moved
    num_moved = _direction_es(driver.current_numerator.value - driver.previous_numerator.value)
    den_moved = _direction_es(
        driver.current_denominator.value - driver.previous_denominator.value
    )
    return (
        f"En el mes el indicador {total_text}: {num_label} {num_moved} (efecto {num_text}) y "
        f"{den_label} {den_moved} (efecto {den_text}). Cifras redondeadas por separado."
    )


def format_no_alerts_es(result: AlertEvaluationResult) -> str:
    word = "revisión evaluada" if result.evaluated_checks == 1 else "revisiones evaluadas"
    return f"Sin alertas este mes ({result.evaluated_checks} {word})."


def format_alerts_coverage_es(result: AlertEvaluationResult) -> str:
    not_eval = len(result.not_evaluated)
    eval_word = "revisión evaluada" if result.evaluated_checks == 1 else "revisiones evaluadas"
    skip_word = "no evaluada" if not_eval == 1 else "no evaluadas"
    return (
        f"Cobertura de alertas: {result.evaluated_checks} {eval_word} y "
        f"{not_eval} {skip_word} ({result.total_checks} en total)."
    )


def format_alerts_not_evaluated_es(
    result: AlertEvaluationResult,
    *,
    bank_labels: Mapping[str, str],
    metric_fallbacks: Mapping[str, str],
) -> str:
    if not result.not_evaluated:
        return "Todas las revisiones configuradas se evaluaron en este mes."
    reason_counts: dict[str, int] = {}
    grouped: dict[tuple[str, str, str], list[str]] = {}
    for item in result.not_evaluated:
        reason_counts[item.reason] = reason_counts.get(item.reason, 0) + 1
        key = (item.alert_code, item.metric_code, item.reason)
        grouped.setdefault(key, []).append(
            bank_labels.get(item.institution_code, item.institution_code)
        )
    lines = ["**Resumen por motivo:**"]
    for reason in sorted(reason_counts):
        label = _ALERT_REASON_LABELS_ES.get(reason, reason)
        lines.append(f"- {label}: {reason_counts[reason]}")
    lines.append("")
    lines.append("**Detalle por regla e indicador:**")
    for (alert_code, metric_code, reason), banks in grouped.items():
        alert_label = _ALERT_LABELS_ES.get(alert_code, alert_code)
        metric_label = display_metric_label(
            metric_code, metric_fallbacks.get(metric_code, metric_code)
        )
        reason_label = _ALERT_REASON_LABELS_ES.get(reason, reason)
        banks_text = ", ".join(banks)
        lines.append(f"- **{alert_label} ({metric_label}):** {reason_label} ({banks_text}).")
    return "\n".join(lines)


def format_alerts_definitions_es(document: AnalyticsDocument) -> str:
    lines: list[str] = []
    for alert_def in active_alert_definitions(document):
        digest = analytics_definition_hash(alert_def)[:12]
        lines.append(
            f"- **Alerta:** {alert_def.code} v{alert_def.definition_version} "
            f"(hash `{digest}`): {alert_def.methodology_description}"
        )
    for driver_def in active_driver_definitions(document):
        digest = analytics_definition_hash(driver_def)[:12]
        lines.append(
            f"- **Descomposición:** {driver_def.code} v{driver_def.definition_version} "
            f"(hash `{digest}`): {driver_def.methodology_description}"
        )
    return "\n".join(lines)


def month_bank_ranking(
    rows: Sequence[PublishedMetric],
    period_end: date,
    definition: RankingDefinition,
    *,
    metric_code: str | None = None,
) -> ComparableRankingResult:
    """Rank one month. A bank with any published metric is covered, so its gap stays visible."""
    scoped = _filter_metric(rows, metric_code)
    covered = institutions_for_metric(rows)
    month_by_code: dict[str, PublishedMetric] = {}
    for row in scoped:
        if row.period_end != period_end:
            continue
        if row.institution_code in month_by_code:
            raise ValueError(f"duplicate bank for month: {row.institution_code}")
        month_by_code[row.institution_code] = row

    observations: list[RankingObservation] = []
    for bank in covered:
        found = month_by_code.get(bank.institution_code)
        if found is None:
            observations.append(RankingObservation(institution_code=bank.institution_code))
        else:
            observations.append(
                RankingObservation(
                    institution_code=found.institution_code,
                    metric_value=found.metric_value,
                    comparability=found.comparability,
                    reporting_scope_code=found.reporting_scope_code,
                    metric_definition_version=found.metric_definition_version,
                    metric_observation_id=found.metric_observation_id,
                )
            )
    return calculate_comparable_ranking(
        observations,
        minimum_banks=definition.minimum_banks,
        allowed_comparabilities=frozenset(item.value for item in definition.comparability),
    )


def ranking_has_rounded_display_collision(
    result: ComparableRankingResult,
    rows_by_code: Mapping[str, PublishedMetric],
) -> bool:
    """Return True when two banks with different exact values format identically."""
    seen_by_display: dict[str, Decimal] = {}
    for entry in result.entries:
        display = format_metric_value(rows_by_code[entry.institution_code])
        prior = seen_by_display.get(display)
        if prior is not None and prior != entry.metric_value:
            return True
        seen_by_display[display] = entry.metric_value
    return False


def format_ranking_coverage_es(
    result: ComparableRankingResult,
    definition: RankingDefinition,
) -> str:
    coverage = (
        f"{result.banks_participating} de {result.banks_covered} "
        "bancos cubiertos con dato comparable"
    )
    if result.reason is None:
        return f"Cobertura del ranking: {coverage}."
    if result.reason == "mixed_scope":
        return (
            "No hay ranking disponible para este mes porque los bancos comparables tienen "
            f"alcances de reporte distintos ({coverage})."
        )
    if result.reason == "mixed_definition_version":
        return (
            "No hay ranking disponible para este mes porque los bancos comparables tienen "
            f"versiones distintas de definición del indicador ({coverage})."
        )
    return (
        "No hay ranking disponible para este mes porque se requieren al menos "
        f"{definition.minimum_banks} bancos comparables ({coverage})."
    )


def format_ranking_excluded_banks_es(
    result: ComparableRankingResult,
    rows_by_code: Mapping[str, PublishedMetric],
    labels_by_code: Mapping[str, str] | None = None,
) -> str | None:
    if not result.excluded_comparability_banks:
        return None
    parts: list[str] = []
    for code in result.excluded_comparability_banks:
        row = rows_by_code[code]
        label = labels_by_code[code] if labels_by_code is not None else row.institution_label
        comp = display_comparability_label(row.comparability).lower()
        parts.append(f"{label} ({comp})")
    return f"Bancos excluidos del ranking por comparabilidad no permitida: {', '.join(parts)}."


def format_ranking_missing_banks_es(
    result: ComparableRankingResult,
    labels_by_code: Mapping[str, str],
) -> str | None:
    if not result.missing_value_banks:
        return None
    names = ", ".join(labels_by_code[code] for code in result.missing_value_banks)
    return (
        "Bancos cubiertos excluidos del ranking por falta de dato publicado "
        f"en este mes: {names}."
    )


def format_ranking_definition_es(
    definition: RankingDefinition,
    result: ComparableRankingResult,
    *,
    scope_label: str | None = None,
) -> str:
    digest = analytics_definition_hash(definition)[:12]
    allowed = ", ".join(
        display_comparability_label(item.value) for item in definition.comparability
    )
    coverage = (
        f"{result.banks_participating} de {result.banks_covered} "
        "bancos cubiertos con dato comparable"
    )
    lines = [
        f"- **Definición del ranking:** {definition.code} v{definition.definition_version} "
        f"(hash `{digest}`)",
        f"- **Comparabilidad permitida:** {allowed}",
        f"- **Mínimo de bancos:** {definition.minimum_banks}",
        f"- **Cobertura:** {coverage}",
        f"- **Metodología:** {definition.methodology_description}",
    ]
    if result.reporting_scope_code is not None:
        resolved_scope = display_scope_label(
            result.reporting_scope_code,
            scope_label or result.reporting_scope_code,
        )
        lines.append(f"- **Alcance:** {resolved_scope}")
    if result.metric_definition_version is not None:
        lines.append(
            f"- **Versión de definición del indicador:** {result.metric_definition_version}"
        )
    if result.metric_observation_ids:
        ids_text = ", ".join(str(obs_id) for obs_id in result.metric_observation_ids)
        lines.append(f"- **Observaciones usadas:** {ids_text}")
    return "\n".join(lines)


def bank_historical_percentile(
    rows: Sequence[PublishedMetric],
    institution_code: str,
    target_period: date,
    definition: PercentileDefinition,
    *,
    metric_code: str | None = None,
) -> HistoricalPercentileResult:
    scoped = _filter_metric(rows, metric_code)
    observations = tuple(
        HistoricalObservation(
            period_end=row.period_end,
            metric_value=row.metric_value,
            comparability=row.comparability,
            metric_definition_version=row.metric_definition_version,
            metric_observation_id=row.metric_observation_id,
        )
        for row in scoped
        if row.institution_code == institution_code
    )
    return calculate_historical_percentile(
        observations,
        target_period,
        window_months=definition.window_months,
        minimum_observations=definition.minimum_observations,
        allowed_comparabilities=frozenset(item.value for item in definition.comparability),
    )


def _split_percentile_missing_months(
    result: HistoricalPercentileResult,
    low_amount_months: Collection[date],
) -> tuple[tuple[date, ...], tuple[date, ...]]:
    hidden_set = {
        month
        for month in low_amount_months
        if result.window_start <= month <= result.window_end
    }
    missing = tuple(month for month in result.missing_months if month not in hidden_set)
    hidden = tuple(sorted(hidden_set))
    return missing, hidden


def format_percentile_summary_es(
    result: HistoricalPercentileResult,
    definition: PercentileDefinition,
    *,
    low_amount_months: Collection[date] = (),
) -> str:
    note = "Compara al banco con su propia historia, no con otros bancos."
    if result.percentile is not None:
        return (
            f"Percentil histórico: {result.percentile:.1f} "
            f"({result.observations_used} de {definition.window_months} meses; "
            "cerca de 0 = de lo más bajo de su historia reciente, "
            "cerca de 100 = de lo más alto). "
            f"{note}"
        )
    if result.reason == "missing_value":
        if result.window_end in low_amount_months:
            return (
                "Percentil histórico: no disponible porque este mes presenta "
                f"{LOW_AMOUNT_TEXT_ES}. {note}"
            )
        return (
            "Percentil histórico: no disponible porque no hay dato publicado para este banco "
            f"en este mes. {note}"
        )
    if result.reason == "not_comparable":
        return (
            "Percentil histórico: no disponible porque el dato de este mes no es comparable "
            f"para el cálculo histórico. {note}"
        )
    return (
        "Percentil histórico: no disponible porque se requieren al menos "
        f"{definition.minimum_observations} meses comparables en la ventana de "
        f"{definition.window_months} meses (disponibles: {result.observations_used}). {note}"
    )


def format_percentile_missing_months_es(
    result: HistoricalPercentileResult,
    *,
    low_amount_months: Collection[date] = (),
) -> str | None:
    missing, hidden = _split_percentile_missing_months(result, low_amount_months)
    parts: list[str] = []
    if missing:
        months = ", ".join(format_month_es(month) for month in missing)
        parts.append(f"Meses sin dato dentro de la ventana histórica: {months}.")
    if hidden:
        months = ", ".join(format_month_es(month) for month in hidden)
        parts.append(
            "Meses con monto muy bajo para calcular dentro de la ventana histórica: "
            f"{months}."
        )
    return " ".join(parts) if parts else None


def format_percentile_definition_es(
    definition: PercentileDefinition,
    result: HistoricalPercentileResult,
    *,
    low_amount_months: Collection[date] = (),
) -> str:
    digest = analytics_definition_hash(definition)[:12]
    lines = [
        f"- **Definición del percentil:** {definition.code} v{definition.definition_version} "
        f"(hash `{digest}`)",
        f"- **Ventana histórica:** {format_month_es(result.window_start)} a "
        f"{format_month_es(result.window_end)} ({result.observations_used} de "
        f"{definition.window_months} meses usados; compara al banco con su propia historia, "
        "no con otros bancos)",
    ]
    if result.metric_observation_ids:
        ids = ", ".join(str(item) for item in result.metric_observation_ids)
        lines.append(f"- **Observaciones usadas:** {ids}")
    missing, hidden = _split_percentile_missing_months(result, low_amount_months)
    if missing:
        missing_text = ", ".join(format_month_es(month) for month in missing)
        lines.append(f"- **Meses sin dato en la ventana:** {missing_text}")
    if hidden:
        hidden_text = ", ".join(format_month_es(month) for month in hidden)
        lines.append(
            f"- **Meses con monto muy bajo para calcular en la ventana:** {hidden_text}"
        )
    if result.excluded_comparability_months:
        excluded_comp = ", ".join(
            format_month_es(month) for month in result.excluded_comparability_months
        )
        lines.append(f"- **Meses excluidos por comparabilidad:** {excluded_comp}")
    if result.excluded_version_months:
        excluded_ver = ", ".join(
            format_month_es(month) for month in result.excluded_version_months
        )
        lines.append(f"- **Meses excluidos por otra versión de definición:** {excluded_ver}")
    return "\n".join(lines)


def format_exact_amount(value: Decimal, unit_code: str) -> str:
    return f"{format(value, ',f')} {unit_code}"


def format_mexico_city_time(timestamp: datetime) -> str:
    local = timestamp.astimezone(MEXICO_CITY_TZ)
    return f"{local:%Y-%m-%d %H:%M:%S} (Ciudad de México)"


def format_source_locator(locator: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for key in sorted(locator):
        value = locator[key]
        if isinstance(value, Mapping):
            inner = ", ".join(f"{subkey}={value[subkey]}" for subkey in sorted(value))
            parts.append(f"{key}: {{{inner}}}")
        else:
            parts.append(f"{key}: {value}")
    return "; ".join(parts)


def _spreadsheet_text(value: str) -> str:
    """Keep a spreadsheet from running a label as a formula."""
    return f"'{value}" if value.startswith(_FORMULA_PREFIXES) else value


def build_month_csv(
    rows: Sequence[PublishedMetric],
    hidden: Sequence[PublishedMetric] = (),
) -> str:
    """Serialize a month's rows to CSV, keeping every exact Decimal value as text.

    A hidden row keeps its bank and has no value.
    """
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        [
            "metric_code",
            "institution_code",
            "institution_label",
            "period_end",
            "metric_value",
            "output_unit_code",
            "display_value",
            "reporting_scope_code",
            "comparability",
            "metric_definition_version",
            "calculated_at",
            "published_at",
        ]
    )
    for row, is_hidden in [*((row, False) for row in rows), *((row, True) for row in hidden)]:
        writer.writerow(
            [
                row.metric_code,
                row.institution_code,
                _spreadsheet_text(row.institution_label),
                row.period_end.isoformat(),
                "" if is_hidden else format(row.metric_value, "f"),
                row.output_unit_code,
                LOW_AMOUNT_TEXT_ES if is_hidden else format_metric_value(row),
                row.reporting_scope_code,
                row.comparability,
                str(row.metric_definition_version),
                row.calculated_at.isoformat(),
                row.published_at.isoformat(),
            ]
        )
    return buffer.getvalue()
