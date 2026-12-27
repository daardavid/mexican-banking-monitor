"""Public metrics client and pure helpers for the Streamlit dashboard."""

from __future__ import annotations

import base64
import calendar
import csv
import io
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from functools import lru_cache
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
    TypeAdapter,
    ValidationError,
)

from mx_bank_monitor.config.loader import (
    ConfigValidationError,
    load_analytics_document,
    load_config_bundle,
)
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
PUBLIC_METRIC_LIGHT_COLUMNS: tuple[str, ...] = tuple(
    column for column in PUBLIC_METRIC_COLUMNS if column != "inputs"
)
REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_PAGE_SIZE = 1000
MAX_LOAD_ATTEMPTS = 3
MAX_PAGE_WORKERS = 4
_DATA_CHANGED_MESSAGE = "Published metrics changed repeatedly during loading."
# Enough digits for any numeric(38, 18) value, times 100, without a first rounding.
_DISPLAY_PRECISION = 60
_DISPLAY_CONTEXT = Context(prec=_DISPLAY_PRECISION, rounding=ROUND_HALF_EVEN)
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


@dataclass(frozen=True, slots=True)
class MetricInputAmount:
    """Light lineage input used by the minimum-amount rule."""

    role: str
    value: Decimal
    unit_code: str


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
    inputs: tuple[MetricInput, ...] = ()
    input_amounts: tuple[MetricInputAmount, ...] = ()
    light_inputs_loaded: bool = False
    calculated_at: AwareDatetime
    published_at: AwareDatetime


class PublishedMetricRows(tuple[PublishedMetric, ...]):
    """Immutable metric rows with precomputed per-metric indexes."""

    _by_metric: Mapping[str, tuple[PublishedMetric, ...]]
    _metric_codes: tuple[str, ...]
    _metadata: _SnapshotMetadata | None
    _institutions_all: tuple[InstitutionSummary, ...]
    _institutions_by_metric: Mapping[str, tuple[InstitutionSummary, ...]]

    def __new__(
        cls,
        rows: Sequence[PublishedMetric],
        *,
        metadata: _SnapshotMetadata | None = None,
    ) -> PublishedMetricRows:
        values = tuple(rows)
        obj = super().__new__(cls, values)
        by_metric: dict[str, list[PublishedMetric]] = {}
        latest_all: dict[str, PublishedMetric] = {}
        latest_by_metric: dict[str, dict[str, PublishedMetric]] = {}
        for row in values:
            by_metric.setdefault(row.metric_code, []).append(row)
            prior = latest_all.get(row.institution_code)
            if prior is None or row.period_end >= prior.period_end:
                latest_all[row.institution_code] = row
            metric_latest = latest_by_metric.setdefault(row.metric_code, {})
            metric_prior = metric_latest.get(row.institution_code)
            if metric_prior is None or row.period_end >= metric_prior.period_end:
                metric_latest[row.institution_code] = row
        object.__setattr__(
            obj,
            "_by_metric",
            MappingProxyType({code: tuple(items) for code, items in by_metric.items()}),
        )
        object.__setattr__(obj, "_metric_codes", tuple(sorted(by_metric)))
        object.__setattr__(obj, "_metadata", metadata)
        object.__setattr__(obj, "_institutions_all", _summarize_institutions(latest_all))
        object.__setattr__(
            obj,
            "_institutions_by_metric",
            MappingProxyType(
                {
                    code: _summarize_institutions(latest)
                    for code, latest in latest_by_metric.items()
                }
            ),
        )
        return obj

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("PublishedMetricRows is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("PublishedMetricRows is immutable")


@dataclass(frozen=True, slots=True)
class InstitutionSummary:
    institution_code: str
    institution_label: str


def _summarize_institutions(
    latest: Mapping[str, PublishedMetric],
) -> tuple[InstitutionSummary, ...]:
    summaries = [
        InstitutionSummary(
            institution_code=code,
            institution_label=item.institution_label,
        )
        for code, item in latest.items()
    ]
    summaries.sort(
        key=lambda item: (item.institution_label.casefold(), item.institution_code)
    )
    return tuple(summaries)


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


@dataclass(frozen=True, slots=True)
class _MinimumInputMetricPlan:
    metric_code: str
    input_count: int


@dataclass(frozen=True, slots=True)
class _SnapshotMetadata:
    count: int
    newest_published_at: datetime | None


_AWARE_DATETIME_ADAPTER = TypeAdapter(AwareDatetime)


@lru_cache(maxsize=8)
def _minimum_input_plan_for_path(
    analytics_path_text: str,
) -> tuple[_MinimumInputMetricPlan, ...]:
    path = Path(analytics_path_text)
    try:
        document = load_analytics_document(path)
    except ConfigValidationError:
        return ()
    try:
        bundle = load_config_bundle(path.parent)
    except ConfigValidationError:
        return ()
    metric_by_code = {}
    for metric in sorted(
        bundle.metrics.metrics, key=lambda item: item.definition_version
    ):
        metric_by_code[metric.code] = metric
    metric_codes = sorted(
        {
            spec.metric_code
            for definition in document.minimum_amounts
            if definition.lifecycle is DefinitionLifecycle.ACTIVE
            for spec in definition.metrics
        }
    )
    plan: list[_MinimumInputMetricPlan] = []
    for metric_code in metric_codes:
        metric_definition = metric_by_code.get(metric_code)
        if metric_definition is None:
            continue
        plan.append(
            _MinimumInputMetricPlan(
                metric_code=metric_code,
                input_count=len(metric_definition.inputs),
            )
        )
    return tuple(plan)


def _published_key(row: PublishedMetric) -> tuple[str, str, date]:
    return (row.metric_code, row.institution_code, row.period_end)


def _parse_metrics_json(response: httpx.Response) -> list[object]:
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
    return payload


def _request_json(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    params: Mapping[str, str],
    *,
    count: bool,
    allow_offset_416: bool = False,
) -> tuple[list[object], httpx.Response] | None:
    headers = {
        "apikey": publishable_key,
        "Accept": "application/json",
    }
    if count:
        headers["Prefer"] = "count=exact"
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
    if allow_offset_416 and response.status_code == 416 and int(params.get("offset", "0")) > 0:
        return None
    if 300 <= response.status_code < 400:
        raise DashboardDataError("Unexpected redirect while loading published metrics.")
    if response.status_code not in (200, 206):
        raise DashboardDataError(
            f"Published metrics request failed with HTTP {response.status_code}."
        )
    return _parse_metrics_json(response), response


def _parse_published_metric(item: object) -> PublishedMetric:
    if not isinstance(item, dict):
        raise DashboardDataError("Published metrics response contained a malformed row.")
    try:
        return PublishedMetric.model_validate(item)
    except (ValidationError, ValueError, TypeError):
        raise DashboardDataError("Published metrics row failed validation.") from None


def _parse_published_metrics(payload: Sequence[object]) -> list[PublishedMetric]:
    return [_parse_published_metric(item) for item in payload]


def _fetch_metadata(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
) -> _SnapshotMetadata:
    params = {
        "select": "published_at",
        "order": "published_at.desc",
        "limit": "1",
    }
    result = _request_json(client, endpoint, publishable_key, params, count=True)
    assert result is not None
    payload, response = result
    content_range = _parse_content_range(response.headers.get("content-range"))
    if content_range.total == 0:
        if payload:
            raise DashboardDataError("Published metrics range disagreed with row count.")
        return _SnapshotMetadata(count=0, newest_published_at=None)
    if content_range.start is None or not payload:
        raise DashboardDataError("Published metrics range disagreed with row count.")

    newest: datetime | None = None
    for item in payload:
        if not isinstance(item, dict):
            raise DashboardDataError("Published metrics response contained a malformed row.")
        raw_published_at = item.get("published_at")
        if type(raw_published_at) is not str:
            raise DashboardDataError("Published metrics row failed validation.")
        try:
            published_at = _AWARE_DATETIME_ADAPTER.validate_python(raw_published_at)
        except (ValidationError, ValueError, TypeError):
            raise DashboardDataError("Published metrics row failed validation.") from None
        if newest is None or published_at > newest:
            newest = published_at
    if newest is None:
        raise DashboardDataError("Published metrics range disagreed with row count.")
    return _SnapshotMetadata(count=content_range.total, newest_published_at=newest)


def _fetch_page(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    *,
    limit: int,
    offset: int,
) -> tuple[list[PublishedMetric], _ContentRange] | None:
    """Read one light page; return None when the table shrank below this offset."""
    params = {
        "select": ",".join(PUBLIC_METRIC_LIGHT_COLUMNS),
        "order": "metric_code,institution_code,period_end",
        "limit": str(limit),
        "offset": str(offset),
    }
    result = _request_json(
        client,
        endpoint,
        publishable_key,
        params,
        count=True,
        allow_offset_416=True,
    )
    if result is None:
        return None
    payload, response = result
    content_range = _parse_content_range(response.headers.get("content-range"))
    return _parse_published_metrics(payload), content_range


def _light_input_select(plan: _MinimumInputMetricPlan) -> str:
    columns = ["metric_code", "institution_code", "period_end"]
    for index in range(plan.input_count + 1):
        columns.extend(
            (
                f"i{index}r:inputs->{index}->>role",
                f"i{index}v:inputs->{index}->>value",
                f"i{index}u:inputs->{index}->>unit_code",
            )
        )
    return ",".join(columns)


def _parse_light_inputs(
    item: dict[str, object],
    plan: _MinimumInputMetricPlan,
) -> tuple[MetricInputAmount, ...]:
    extra_index = plan.input_count
    if any(
        item.get(f"i{extra_index}{suffix}") is not None
        for suffix in ("r", "v", "u")
    ):
        raise DashboardDataError("Published metrics have more inputs than expected.")
    amounts: list[MetricInputAmount] = []
    for index in range(plan.input_count):
        role = item.get(f"i{index}r")
        raw_value = item.get(f"i{index}v")
        unit_code = item.get(f"i{index}u")
        if role is None and raw_value is None and unit_code is None:
            continue
        if (
            type(role) is not str
            or not role
            or type(raw_value) is not str
            or not raw_value
            or type(unit_code) is not str
            or not unit_code
        ):
            raise DashboardDataError("Published metrics light input failed validation.")
        try:
            value = _parse_exact_decimal(raw_value)
        except ValueError:
            raise DashboardDataError(
                "Published metrics light input failed validation."
            ) from None
        amounts.append(MetricInputAmount(role=role, value=value, unit_code=unit_code))
    return tuple(amounts)


type PublishedMetricKey = tuple[str, str, date]
type MetricLightInputRow = tuple[PublishedMetricKey, tuple[MetricInputAmount, ...]]
type MetricDetailPage = tuple[list[tuple[PublishedMetricKey, PublishedMetric]], _ContentRange]


def _fetch_light_input_page(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    plan: _MinimumInputMetricPlan,
    *,
    limit: int,
    offset: int,
) -> tuple[list[MetricLightInputRow], _ContentRange] | None:
    params = {
        "select": _light_input_select(plan),
        "metric_code": f"eq.{plan.metric_code}",
        "order": "metric_code,institution_code,period_end",
        "limit": str(limit),
        "offset": str(offset),
    }
    result = _request_json(
        client,
        endpoint,
        publishable_key,
        params,
        count=True,
        allow_offset_416=True,
    )
    if result is None:
        return None
    payload, response = result
    content_range = _parse_content_range(response.headers.get("content-range"))
    parsed: list[MetricLightInputRow] = []
    for item in payload:
        if not isinstance(item, dict):
            raise DashboardDataError("Published metrics response contained a malformed row.")
        raw_metric_code = item.get("metric_code")
        raw_institution_code = item.get("institution_code")
        try:
            period_end = _parse_strict_date(item.get("period_end"))
        except ValueError:
            raise DashboardDataError("Published metrics row failed validation.") from None
        if (
            type(raw_metric_code) is not str
            or raw_metric_code != plan.metric_code
            or type(raw_institution_code) is not str
            or not raw_institution_code
        ):
            raise DashboardDataError("Published metrics row failed validation.")
        key = (raw_metric_code, raw_institution_code, period_end)
        parsed.append((key, _parse_light_inputs(item, plan)))
    return parsed, content_range


def _parallel_map[ItemT, ResultT](
    function: Callable[[ItemT], ResultT],
    items: Sequence[ItemT],
) -> list[ResultT]:
    if not items:
        return []
    if len(items) == 1:
        return [function(items[0])]
    workers = min(MAX_PAGE_WORKERS, len(items))
    with ThreadPoolExecutor(max_workers=workers) as executor:
        return list(executor.map(function, items))


def _load_snapshot_once(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    *,
    page_size: int,
) -> tuple[tuple[PublishedMetric, ...], _SnapshotMetadata] | None:
    """Read all light rows and confirm count and newest published_at stayed the same."""
    before = _fetch_metadata(client, endpoint, publishable_key)
    count = before.count
    offsets = tuple(range(0, count, page_size))

    def fetch_main_page(offset: int) -> tuple[list[PublishedMetric], _ContentRange] | None:
        return _fetch_page(
            client,
            endpoint,
            publishable_key,
            limit=page_size,
            offset=offset,
        )

    collected: list[PublishedMetric] = []
    seen_keys: set[PublishedMetricKey] = set()
    main_pages = _parallel_map(fetch_main_page, offsets)
    for offset, page in zip(offsets, main_pages, strict=True):
        if page is None:
            return None
        page_rows, content_range = page
        if content_range.total != count:
            return None
        if content_range.start is None:
            raise DashboardDataError(
                "Published metrics paging ended before reaching total."
            )
        assert content_range.end is not None
        expected_page_len = content_range.end - content_range.start + 1
        if content_range.start != offset or len(page_rows) != expected_page_len:
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        if len(page_rows) != min(page_size, count - offset):
            return None
        for row in page_rows:
            key = _published_key(row)
            if key in seen_keys:
                return None
            seen_keys.add(key)
            collected.append(row)
    if len(collected) != count:
        return None

    after = _fetch_metadata(client, endpoint, publishable_key)
    if after != before:
        return None
    return tuple(collected), after


def load_published_metrics(
    client: httpx.Client,
    base_url: str,
    publishable_key: str,
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[PublishedMetric, ...]:
    """Load every light row from public.regulatory_bank_metrics_v1 through Supabase REST."""
    if type(page_size) is not int or page_size < 1:
        raise DashboardDataError("Page size must be a positive integer.")
    validated_url = validate_supabase_url(base_url)
    validated_key = require_publishable_key(publishable_key)
    endpoint = f"{validated_url}/rest/v1/{PUBLIC_TABLE}"

    for _ in range(MAX_LOAD_ATTEMPTS):
        snapshot = _load_snapshot_once(
            client,
            endpoint,
            validated_key,
            page_size=page_size,
        )
        if snapshot is None:
            continue
        rows, metadata = snapshot
        return PublishedMetricRows(rows, metadata=metadata)

    raise DashboardDataError(_DATA_CHANGED_MESSAGE)


def light_input_metric_codes() -> tuple[str, ...]:
    return tuple(
        item.metric_code
        for item in _minimum_input_plan_for_path(str(DEFAULT_ANALYTICS_PATH))
    )


def _light_input_plan_for_metric(metric_code: str) -> _MinimumInputMetricPlan:
    for item in _minimum_input_plan_for_path(str(DEFAULT_ANALYTICS_PATH)):
        if item.metric_code == metric_code:
            return item
    raise DashboardDataError("Unknown metric for minimum amount inputs.")


def snapshot_metadata(
    rows: Sequence[PublishedMetric],
) -> tuple[int, datetime | None]:
    if isinstance(rows, PublishedMetricRows) and rows._metadata is not None:
        return rows._metadata.count, rows._metadata.newest_published_at
    newest: datetime | None = None
    for row in rows:
        if newest is None or row.published_at > newest:
            newest = row.published_at
    return len(rows), newest


def load_published_metric_light_inputs(
    client: httpx.Client,
    base_url: str,
    publishable_key: str,
    *,
    metric_code: str,
    expected_count: int,
    expected_newest_published_at: datetime | None,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[MetricLightInputRow, ...]:
    """Load the light inputs of one metric after confirming the same dataset snapshot."""
    if type(page_size) is not int or page_size < 1:
        raise DashboardDataError("Page size must be a positive integer.")
    validated_url = validate_supabase_url(base_url)
    validated_key = require_publishable_key(publishable_key)
    endpoint = f"{validated_url}/rest/v1/{PUBLIC_TABLE}"
    plan = _light_input_plan_for_metric(metric_code)
    expected_metadata = _SnapshotMetadata(
        count=expected_count,
        newest_published_at=expected_newest_published_at,
    )
    before = _fetch_metadata(client, endpoint, validated_key)
    if before != expected_metadata:
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)

    first = _fetch_light_input_page(
        client,
        endpoint,
        validated_key,
        plan,
        limit=page_size,
        offset=0,
    )
    if first is None:
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)
    first_rows, content_range = first
    total = content_range.total
    all_rows: list[MetricLightInputRow] = []
    if total == 0:
        if content_range.start is not None or first_rows:
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
    else:
        if content_range.start != 0 or content_range.end is None:
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        if content_range.end - content_range.start + 1 != len(first_rows):
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        if len(first_rows) != min(page_size, total):
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)
        all_rows.extend(first_rows)
        offsets = tuple(range(page_size, total, page_size))

        def fetch_light_page(offset: int) -> list[MetricLightInputRow] | None:
            result = _fetch_light_input_page(
                client,
                endpoint,
                validated_key,
                plan,
                limit=page_size,
                offset=offset,
            )
            if result is None:
                return None
            page_rows, page_range = result
            if page_range.total != total or page_range.start != offset:
                return None
            if page_range.end is None:
                return None
            if page_range.end - page_range.start + 1 != len(page_rows):
                raise DashboardDataError(
                    "Published metrics range disagreed with returned rows."
                )
            if len(page_rows) != min(page_size, total - offset):
                return None
            return page_rows

        for page_rows in _parallel_map(fetch_light_page, offsets):
            if page_rows is None:
                raise DashboardDataError(_DATA_CHANGED_MESSAGE)
            all_rows.extend(page_rows)
        if len(all_rows) != total:
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)
        keys = [key for key, _ in all_rows]
        if len(set(keys)) != len(keys):
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)

    after = _fetch_metadata(client, endpoint, validated_key)
    if after != expected_metadata:
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)
    return tuple(all_rows)


def with_light_inputs(
    rows: Sequence[PublishedMetric],
    metric_code: str,
    light_inputs: Sequence[MetricLightInputRow],
) -> PublishedMetricRows:
    """Attach light inputs of one metric and mark that metric's inputs as loaded."""
    by_key: dict[PublishedMetricKey, tuple[MetricInputAmount, ...]] = {}
    for key, amounts in light_inputs:
        if key in by_key:
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)
        by_key[key] = amounts
    expected_keys = {
        (row.metric_code, row.institution_code, row.period_end)
        for row in rows
        if row.metric_code == metric_code
    }
    if set(by_key) != expected_keys:
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)
    updated: list[PublishedMetric] = []
    for row in rows:
        if row.metric_code == metric_code:
            key = (row.metric_code, row.institution_code, row.period_end)
            updated.append(
                row.model_copy(
                    update={
                        "input_amounts": by_key[key],
                        "light_inputs_loaded": True,
                    }
                )
            )
        else:
            updated.append(row)
    metadata = rows._metadata if isinstance(rows, PublishedMetricRows) else None
    return PublishedMetricRows(updated, metadata=metadata)


@dataclass(frozen=True, slots=True)
class MetricDetailExpectation:
    metric_code: str
    institution_code: str
    period_end: date
    metric_value: Decimal
    published_at: datetime
    metric_definition_version: int

    @property
    def key(self) -> PublishedMetricKey:
        return (self.metric_code, self.institution_code, self.period_end)


def metric_detail_expectation(row: PublishedMetric) -> MetricDetailExpectation:
    return MetricDetailExpectation(
        metric_code=row.metric_code,
        institution_code=row.institution_code,
        period_end=row.period_end,
        metric_value=row.metric_value,
        published_at=row.published_at,
        metric_definition_version=row.metric_definition_version,
    )


def _parse_detail_row_key(item: object) -> PublishedMetricKey:
    if not isinstance(item, dict):
        raise DashboardDataError("Published metrics response contained a malformed row.")
    raw_metric_code = item.get("metric_code")
    raw_institution_code = item.get("institution_code")
    try:
        period_end = _parse_strict_date(item.get("period_end"))
    except ValueError:
        raise DashboardDataError("Published metrics row failed validation.") from None
    if (
        type(raw_metric_code) is not str
        or not raw_metric_code
        or type(raw_institution_code) is not str
        or not raw_institution_code
    ):
        raise DashboardDataError("Published metrics row failed validation.")
    return (raw_metric_code, raw_institution_code, period_end)


def _fetch_detail_page(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    *,
    metric_code: str,
    asked: Mapping[PublishedMetricKey, MetricDetailExpectation],
    limit: int,
    offset: int,
) -> MetricDetailPage | None:
    institutions = sorted({item.institution_code for item in asked.values()})
    periods = sorted({item.period_end.isoformat() for item in asked.values()})
    params = {
        "select": ",".join(PUBLIC_METRIC_COLUMNS),
        "metric_code": f"eq.{metric_code}",
        "institution_code": f"in.({','.join(institutions)})",
        "period_end": f"in.({','.join(periods)})",
        "order": "metric_code,institution_code,period_end",
        "limit": str(limit),
        "offset": str(offset),
    }
    result = _request_json(
        client,
        endpoint,
        publishable_key,
        params,
        count=True,
        allow_offset_416=offset > 0,
    )
    if result is None:
        return None
    payload, response = result
    content_range = _parse_content_range(response.headers.get("content-range"))
    if content_range.start is not None:
        if content_range.end is None:
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        if content_range.end - content_range.start + 1 != len(payload):
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
    rows: list[tuple[PublishedMetricKey, PublishedMetric]] = []
    for item in payload:
        key = _parse_detail_row_key(item)
        expected = asked.get(key)
        if expected is None:
            continue
        row = _parse_published_metric(item)
        if (
            row.metric_code != expected.metric_code
            or row.institution_code != expected.institution_code
            or row.period_end != expected.period_end
            or row.metric_value != expected.metric_value
            or row.published_at != expected.published_at
            or row.metric_definition_version != expected.metric_definition_version
        ):
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)
        rows.append((key, row))
    return rows, content_range


def load_published_metric_details(
    client: httpx.Client,
    base_url: str,
    publishable_key: str,
    expectations: Sequence[MetricDetailExpectation],
    *,
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[PublishedMetric, ...]:
    """Fetch full detail rows in one request per metric and verify each asked key once."""
    if type(page_size) is not int or page_size < 1:
        raise DashboardDataError("Page size must be a positive integer.")
    validated_url = validate_supabase_url(base_url)
    validated_key = require_publishable_key(publishable_key)
    endpoint = f"{validated_url}/rest/v1/{PUBLIC_TABLE}"
    by_key: dict[PublishedMetricKey, MetricDetailExpectation] = {}
    for expectation in expectations:
        existing = by_key.get(expectation.key)
        if existing is not None:
            if existing != expectation:
                raise DashboardDataError(_DATA_CHANGED_MESSAGE)
            continue
        by_key[expectation.key] = expectation
    if not by_key:
        return ()
    groups: dict[str, dict[PublishedMetricKey, MetricDetailExpectation]] = {}
    for key, expectation in by_key.items():
        groups.setdefault(expectation.metric_code, {})[key] = expectation
    metric_codes = tuple(sorted(groups))

    def first_page(metric_code: str) -> MetricDetailPage | None:
        return _fetch_detail_page(
            client,
            endpoint,
            validated_key,
            metric_code=metric_code,
            asked=groups[metric_code],
            limit=page_size,
            offset=0,
        )

    collected: dict[PublishedMetricKey, PublishedMetric] = {}
    page_tasks: list[tuple[str, int, int]] = []

    def collect(
        rows: Sequence[tuple[PublishedMetricKey, PublishedMetric]],
    ) -> None:
        for key, row in rows:
            if key in collected:
                raise DashboardDataError(_DATA_CHANGED_MESSAGE)
            collected[key] = row

    for metric_code, first in zip(
        metric_codes, _parallel_map(first_page, metric_codes), strict=True
    ):
        if first is None:
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)
        rows, content_range = first
        total = content_range.total
        if total == 0:
            if content_range.start is not None or rows:
                raise DashboardDataError(
                    "Published metrics range disagreed with returned rows."
                )
            continue
        if content_range.start != 0 or content_range.end is None:
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        if content_range.end - content_range.start + 1 != min(page_size, total):
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        collect(rows)
        for offset in range(page_size, total, page_size):
            page_tasks.append((metric_code, offset, total))

    def next_page(
        task: tuple[str, int, int],
    ) -> MetricDetailPage | None:
        metric_code, offset, total = task
        result = _fetch_detail_page(
            client,
            endpoint,
            validated_key,
            metric_code=metric_code,
            asked=groups[metric_code],
            limit=page_size,
            offset=offset,
        )
        if result is None:
            return None
        rows, content_range = result
        if (
            content_range.total != total
            or content_range.start != offset
            or content_range.end is None
        ):
            return None
        if content_range.end - content_range.start + 1 != min(page_size, total - offset):
            raise DashboardDataError("Published metrics range disagreed with returned rows.")
        return rows, content_range

    for page in _parallel_map(next_page, page_tasks):
        if page is None:
            raise DashboardDataError(_DATA_CHANGED_MESSAGE)
        collect(page[0])

    if set(collected) != set(by_key):
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)
    return tuple(collected[expectation.key] for expectation in by_key.values())


def load_published_metric_detail(
    client: httpx.Client,
    base_url: str,
    publishable_key: str,
    *,
    metric_code: str,
    institution_code: str,
    period_end: date,
    expected_metric_value: Decimal,
    expected_published_at: datetime,
    expected_metric_definition_version: int,
) -> PublishedMetric:
    """Fetch one full row by its exact key and confirm it is the displayed publication."""
    validated_url = validate_supabase_url(base_url)
    validated_key = require_publishable_key(publishable_key)
    endpoint = f"{validated_url}/rest/v1/{PUBLIC_TABLE}"
    params = {
        "select": ",".join(PUBLIC_METRIC_COLUMNS),
        "metric_code": f"eq.{metric_code}",
        "institution_code": f"eq.{institution_code}",
        "period_end": f"eq.{period_end.isoformat()}",
        "limit": "2",
    }
    result = _request_json(client, endpoint, validated_key, params, count=False)
    assert result is not None
    payload, _ = result
    rows = _parse_published_metrics(payload)
    if len(rows) != 1:
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)
    row = rows[0]
    if (
        row.metric_code != metric_code
        or row.institution_code != institution_code
        or row.period_end != period_end
        or row.metric_value != expected_metric_value
        or row.published_at != expected_published_at
        or row.metric_definition_version != expected_metric_definition_version
    ):
        raise DashboardDataError(_DATA_CHANGED_MESSAGE)
    return row


def with_unique_labels(rows: Sequence[PublishedMetric]) -> tuple[PublishedMetric, ...]:
    """Add the code to any bank label that more than one bank uses."""
    codes_by_label: dict[str, set[str]] = {}
    for row in rows:
        codes_by_label.setdefault(row.institution_label, set()).add(row.institution_code)
    if not any(len(codes) > 1 for codes in codes_by_label.values()):
        return rows if isinstance(rows, PublishedMetricRows) else tuple(rows)
    updated = tuple(
        row.model_copy(
            update={"institution_label": f"{row.institution_label} ({row.institution_code})"}
        )
        if len(codes_by_label[row.institution_label]) > 1
        else row
        for row in rows
    )
    if isinstance(rows, PublishedMetricRows):
        return PublishedMetricRows(updated, metadata=rows._metadata)
    return updated


def metric_codes(rows: Sequence[PublishedMetric]) -> tuple[str, ...]:
    if isinstance(rows, PublishedMetricRows):
        return rows._metric_codes
    return tuple(sorted({row.metric_code for row in rows}))


def rows_for_metric(
    rows: Sequence[PublishedMetric],
    metric_code: str,
) -> tuple[PublishedMetric, ...]:
    if isinstance(rows, PublishedMetricRows):
        return rows._by_metric.get(metric_code, ())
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
    if metric_code is not None:
        return rows_for_metric(rows, metric_code)
    if isinstance(rows, PublishedMetricRows):
        return rows
    return tuple(rows)


def institutions_for_metric(
    rows: Sequence[PublishedMetric],
    *,
    metric_code: str | None = None,
) -> tuple[InstitutionSummary, ...]:
    if isinstance(rows, PublishedMetricRows):
        if metric_code is None:
            return rows._institutions_all
        return rows._institutions_by_metric.get(metric_code, ())
    scoped = _filter_metric(rows, metric_code)
    latest_by_code: dict[str, PublishedMetric] = {}
    for row in scoped:
        prior = latest_by_code.get(row.institution_code)
        if prior is None or row.period_end >= prior.period_end:
            latest_by_code[row.institution_code] = row
    return _summarize_institutions(latest_by_code)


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
    scaled = (
        _DISPLAY_CONTEXT.multiply(value, Decimal("100"))
        if display_format == "percent"
        else value
    )
    quantizer = _DISPLAY_CONTEXT.scaleb(Decimal(1), -decimal_places)
    rounded = _DISPLAY_CONTEXT.quantize(scaled, quantizer)
    if rounded == 0:
        return _DISPLAY_CONTEXT.quantize(Decimal(0), quantizer)
    return rounded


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
    resolved_by_metric: dict[
        str,
        tuple[MinimumAmountDefinition, MinimumAmountMetricSpec, Decimal] | None,
    ] = {}
    with localcontext() as context:
        context.prec = _DISPLAY_PRECISION
        for row in rows:
            if row.metric_code not in resolved_by_metric:
                resolved = minimum_amount_for_metric(document, row.metric_code)
                if resolved is None:
                    resolved_by_metric[row.metric_code] = None
                else:
                    definition, spec = resolved
                    resolved_by_metric[row.metric_code] = (
                        definition,
                        spec,
                        definition.minimum_amount * spec.base_divisor,
                    )
            cached = resolved_by_metric[row.metric_code]
            if cached is None:
                visible.append(row)
                continue
            definition, spec, threshold = cached
            if not (row.inputs or row.input_amounts or row.light_inputs_loaded):
                raise DashboardDataError(
                    f"Light inputs for {row.metric_code} were not loaded."
                )
            base_inputs: dict[str, tuple[Decimal, str]] = {}
            input_source = row.inputs if row.inputs else row.input_amounts
            for item in input_source:
                role = item.role
                if role not in spec.base_roles:
                    continue
                if role in base_inputs:
                    raise DashboardDataError(
                        f"Duplicate base role {role} for {row.metric_code} "
                        f"of {row.institution_code} in {row.period_end.isoformat()}."
                    )
                base_inputs[role] = (item.value, item.unit_code)
            for role in spec.base_roles:
                if role not in base_inputs:
                    raise DashboardDataError(
                        f"Missing base role {role} for {row.metric_code} "
                        f"of {row.institution_code} in {row.period_end.isoformat()}."
                    )
            total = sum(
                (base_inputs[role][0] for role in spec.base_roles),
                Decimal(0),
            )
            for role in spec.base_roles:
                if base_inputs[role][1] != definition.unit_code:
                    raise DashboardDataError(
                        f"Base role {role} of {row.metric_code} for {row.institution_code} "
                        f"in {row.period_end.isoformat()} must use {definition.unit_code}."
                    )
            if total < threshold:
                hidden.append(row)
            else:
                visible.append(row)
    metadata = rows._metadata if isinstance(rows, PublishedMetricRows) else None
    return (
        PublishedMetricRows(visible, metadata=metadata),
        PublishedMetricRows(hidden, metadata=metadata),
    )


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


def _alert_window_start(period_end: date, window_months: int) -> date:
    total_months = period_end.year * 12 + (period_end.month - 1)
    start_year, start_month_zero = divmod(total_months - (window_months - 1), 12)
    return _month_end(start_year, start_month_zero + 1)


def month_alerts(
    rows: Sequence[PublishedMetric],
    period_end: date,
    document: AnalyticsDocument,
    hidden: Sequence[PublishedMetric] = (),
) -> AlertEvaluationResult:
    """Evaluate all active alert rules for one month over all published metrics and banks."""
    rules = _build_alert_rules(document)
    previous_month = period_end.replace(day=1) - timedelta(days=1)
    window_starts: dict[str, date] = {}
    special_periods: dict[str, set[date]] = {}
    for rule in rules:
        if isinstance(rule, (PercentileExtremeRule, LargestChangeRule)):
            start = _alert_window_start(period_end, rule.window_months)
            for code in rule.metric_codes:
                existing_start = window_starts.get(code)
                if existing_start is None or start < existing_start:
                    window_starts[code] = start
        else:
            for code in rule.metric_codes:
                special_periods.setdefault(code, set()).update((period_end, previous_month))
    alert_metric_codes = sorted(set(window_starts) | set(special_periods))
    covered_codes = {row.institution_code for row in rows}
    covered_codes.update(row.institution_code for row in hidden)

    def row_needed(row: PublishedMetric) -> bool:
        start = window_starts.get(row.metric_code)
        if start is not None:
            return start <= row.period_end <= period_end
        return row.period_end in special_periods.get(row.metric_code, set())

    if isinstance(rows, PublishedMetricRows):
        alert_rows = [
            row
            for code in alert_metric_codes
            for row in rows_for_metric(rows, code)
            if row_needed(row)
        ]
    else:
        alert_rows = [row for row in rows if row_needed(row)]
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
        for row in alert_rows
    )
    result = evaluate_alerts(
        observations,
        period_end,
        rules,
        covered_institutions=covered_codes,
    )
    previous_month_end = period_end.replace(day=1) - timedelta(days=1)
    hidden_now: set[tuple[str, str]] = set()
    hidden_before: set[tuple[str, str]] = set()
    for row in hidden:
        if row.period_end == period_end:
            hidden_now.add((row.metric_code, row.institution_code))
        elif row.period_end == previous_month_end:
            hidden_before.add((row.metric_code, row.institution_code))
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
