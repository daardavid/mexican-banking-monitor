"""Build, merge, and check the public bank-health JSON file."""

from __future__ import annotations

import calendar
import re
import unicodedata
from collections import defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Final, cast

from mx_bank_monitor.domain.savings_rates import mexico_city_date
from mx_bank_monitor.ingestion.public_data import (
    MAX_PUBLIC_FILE_BYTES,
    PublicDataError,
    exact_keys,
    list_value,
    mapping,
    parse_iso_date,
    read_json_file,
    text,
)
from mx_bank_monitor.ingestion.public_data import (
    decimal as _shared_decimal,
)

FUENTE: Final = "CNBV"
URL_CNBV: Final = "https://portafolioinfo.cnbv.gob.mx/portafolioinformacion/forms/allitems.aspx"
URL_METRICAS: Final = "https://portafolioinfo.cnbv.gob.mx/Paginas/Inicio.aspx"

METRIC_CODES: Final = (
    "delinquency_ratio",
    "return_on_assets",
    "return_on_equity",
)
INDICATOR_CODES: Final = (
    "bank_icap",
    "sofipo_nicap",
    "sofipo_performing_loans",
    "sofipo_past_due_loans",
    "sofipo_net_income_ytd",
)

# Same small-base rule as the monitor and the static site (minimum_ratio_base v2).
MINIMUM_BASE: Final = Decimal("250000000")
MINIMUM_BASE_UNIT: Final = "MXN"
_BALANCES: Final = tuple(f"balance_m{month:02d}" for month in range(12))
BASE_ROLES: Final[dict[str, tuple[tuple[str, ...], int]]] = {
    "delinquency_ratio": (("stage_3", "stages_1_2"), 1),
    "return_on_assets": (_BALANCES, 12),
    "return_on_equity": (_BALANCES, 12),
}
SMALL_BASE_REASON: Final = {
    "delinquency_ratio": "Presta muy poco para que este porcentaje sea útil",
    "return_on_assets": "Sus activos son muy chicos para que este porcentaje sea útil",
    "return_on_equity": "Su capital es muy chico para que este porcentaje sea útil",
}
SOFIPO_MOROSIDAD_CALC: Final = (
    "Cartera vencida entre cartera total. Cálculo nuestro con datos de la CNBV"
)
BANK_MOROSIDAD_CALC: Final = "Cartera vencida entre cartera total, en porcentaje."
ROA_CALC: Final = (
    "Ganancia de los últimos 12 meses entre el promedio de sus activos, en porcentaje."
)
ROE_CALC: Final = (
    "Ganancia de los últimos 12 meses entre el promedio de su capital contable, en porcentaje."
)

CENT: Final = Decimal("0.01")
HUNDRED: Final = Decimal("100")
HISTORY_MONTHS: Final = 13

# Named rules for check-public-data --kind salud.
# Minimum published institution counts.
MIN_BANKS: Final = 40
MIN_SOFIPOS: Final = 25
# Institutions of the current file that the new source files may lack in one run. They are carried
# with their last record; more than this looks like an incomplete file and blocks the publication.
MAX_MISSING_BANKS: Final = 2
MAX_MISSING_SOFIPOS: Final = 3
# Real institution codes from config/institutions.yml.
REQUIRED_BANKS: Final = frozenset(
    {
        "bbva_mexico",
        "santander",
        "banamex",
        "banorte",
        "hsbc",
        "scotiabank",
        "inbursa",
        "banco_azteca",
    }
)
# Valid published ranges in percentage points.
ICAP_MIN: Final = Decimal("-100")
ICAP_MAX: Final = Decimal("2000")
IMOR_MIN: Final = Decimal("0")
IMOR_MAX: Final = Decimal("100")
# A capital value read from one file only is held when it moves more than both limits from the
# last month that two files confirm.
WILD_CAPITAL_POINTS: Final = Decimal("5")
WILD_CAPITAL_RATIO: Final = Decimal("0.5")
# In the 13 months to October 2026 at most one bank a month was held. Many mean a misread file.
MAX_HELD_BANKS: Final = 3
MAX_DISPUTED_BANKS: Final = 10
# A revision is not blocked for one or a few corrected values; only a large share blocks.
MAX_NEW_NULL_SHARE: Final = Decimal("0.20")
MAX_REVISED_SHARE: Final = Decimal("0.25")
# Shares are measured per kind and field; this many corrected values never block by themselves.
MIN_REVISED_TO_BLOCK: Final = 6
# Median absolute month-to-month change limits for a newly published month.
MEDIAN_ICAP_CHANGE_LIMIT: Final = Decimal("5")
MEDIAN_IMOR_CHANGE_LIMIT: Final = Decimal("3")
MAX_HEALTH_TEXT_LENGTH: Final = 500
MAX_HEALTH_ID_LENGTH: Final = 80
MAX_HEALTH_DECIMAL_LENGTH: Final = 80

HEALTH_TOP_KEYS: Final = (
    "version",
    "generado",
    "instituciones",
    "historia",
    "arrastradas",
    "avisos",
)
INSTITUTION_KEYS: Final = (
    "id",
    "tipo",
    "nombre",
    "nombre_cnbv",
    "nombre_legal",
    "capital",
    "categoria",
    "morosidad",
    "roa",
    "roe",
    "utilidad",
)
DATUM_REQUIRED_KEYS: Final = ("valor", "periodo", "estado", "publicado", "fuente", "url")
DATUM_KEYS: Final = (
    *DATUM_REQUIRED_KEYS,
    "calculo",
    "archivo",
    "motivo",
    "nota",
)
HISTORY_KEYS: Final = ("capital", "morosidad")
HISTORY_ENTRY_KEYS: Final = ("periodo", "valor", "estado", "nombre")
INSTITUTION_DATUM_FIELDS: Final = ("capital", "morosidad", "roa", "roe", "utilidad")

_DECIMAL_RE: Final = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]+$")
_FOOTNOTE_END: Final = re.compile(r"\s*(?:\*+|/\s*\d+|\d+\s*/|[⁰¹²³⁴⁵⁶⁷⁸⁹]+\s*/?)\s*$")


class PublicHealthError(PublicDataError):
    """The public health data could not be built, merged, or checked safely."""


def to_decimal(value: Any, *, allow_none: bool = True) -> Decimal | None:
    if value is None:
        if allow_none:
            return None
        raise PublicHealthError("Número requerido")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, (bool, float)):
        raise PublicHealthError("Número inválido")
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            if allow_none:
                return None
            raise PublicHealthError("Número requerido")
        try:
            dec = Decimal(stripped)
        except InvalidOperation:
            raise PublicHealthError("Número inválido") from None
    else:
        raise PublicHealthError("Número inválido")
    if not dec.is_finite():
        raise PublicHealthError("Número no finito")
    return dec


def _quantize_cent(dec: Decimal) -> Decimal:
    quantized = dec.quantize(CENT, rounding=ROUND_HALF_UP)
    if quantized == 0:
        quantized = Decimal("0.00")
    return quantized


def pct_str(value: Decimal) -> str:
    return format(_quantize_cent(value), "f")


def ratio_to_pct_str(value: Decimal) -> str:
    return pct_str(value * HUNDRED)


def money_str(value: Decimal) -> str:
    return format(_quantize_cent(value), "f")


def clean_label(raw: str | None) -> str:
    current = "" if raw is None else str(raw).strip()
    while True:
        cleaned = _FOOTNOTE_END.sub("", current).strip()
        if cleaned == current:
            return cleaned
        current = cleaned


def has_footnote(raw: str | None) -> bool:
    current = "" if raw is None else str(raw).strip()
    return clean_label(current) != current


def normalize_name(value: str | None) -> str:
    if not value:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(value))
    ascii_text = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    ascii_text = ascii_text.casefold()
    return re.sub(r"[^a-z0-9]", "", ascii_text)


def same_name(left: str | None, right: str | None) -> bool:
    first, second = normalize_name(left), normalize_name(right)
    if not first or not second:
        return first == second
    return first == second or first in second or second in first


def parse_period(value: Any, *, allow_none: bool = False) -> str | None:
    if value is None:
        if allow_none:
            return None
        raise PublicHealthError("Falta periodo")
    raw = str(value)
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise PublicHealthError(f"Periodo inválido: {raw!r}")
    try:
        date.fromisoformat(raw)
    except ValueError:
        raise PublicHealthError(f"Periodo inválido: {raw!r}") from None
    return raw


def pub_date(published_at: Any, origen: str = "publicado") -> str | None:
    if origen == "local" or not published_at:
        return None
    if isinstance(published_at, datetime):
        moment = published_at
    elif isinstance(published_at, date):
        return published_at.isoformat()
    else:
        raw = str(published_at)
        if not re.match(r"^\d{4}-\d{2}-\d{2}", raw):
            return None
        try:
            moment = datetime.fromisoformat(raw)
        except ValueError:
            return None
    if moment.tzinfo is not None:
        # Central Mexico has had no daylight saving time since 2022.
        moment = moment.astimezone(timezone(timedelta(hours=-6)))
    return moment.date().isoformat()


def month_end(year: int, month: int) -> str:
    return f"{year:04d}-{month:02d}-{calendar.monthrange(year, month)[1]:02d}"


def add_month(year: int, month: int, delta: int) -> tuple[int, int]:
    index = year * 12 + (month - 1) + delta
    return index // 12, index % 12 + 1


def last_n_months(end_period: str, count: int = HISTORY_MONTHS) -> list[str]:
    year, month, _ = (int(part) for part in end_period.split("-"))
    result: list[str] = []
    for delta in range(-(count - 1), 1):
        next_year, next_month = add_month(year, month, delta)
        result.append(month_end(next_year, next_month))
    return result


def motivo_from_reason(estado: str | None, reason: str | None) -> str:
    content = reason or ""
    if "nicap=n.c." in content:
        return "La CNBV dice que no se puede calcular"
    if "n.a." in content:
        return "La CNBV dice que no aplica"
    if "n.d." in content:
        return "La CNBV dice que no está disponible"
    if "official files disagree" in content:
        return "Dos archivos de la CNBV tienen números distintos"
    if "requirement=0" in content:
        return "Sin requerimiento de capital; no se calcula"
    if estado == "not_verified":
        return "La CNBV publicó un número, pero no pudimos comprobarlo"
    return "Sin número en el archivo de la CNBV"


def _archivo(row: Mapping[str, Any]) -> str | None:
    sources = row.get("sources")
    if isinstance(sources, list):
        for item in sources:
            if isinstance(item, dict) and item.get("file_name"):
                return str(item["file_name"])
    return None


def _base_datum(
    periodo: str,
    valor: str | None,
    estado: str,
    publicado: str | None,
    url: str,
    *,
    calculo: str | None = None,
    archivo: str | None = None,
    motivo: str | None = None,
    nota: bool | None = None,
) -> dict[str, Any]:
    datum: dict[str, Any] = {
        "valor": valor,
        "periodo": periodo,
        "estado": estado,
        "publicado": publicado,
        "fuente": FUENTE,
        "url": url,
    }
    if calculo:
        datum["calculo"] = calculo
    if archivo:
        datum["archivo"] = archivo
    if valor is None and motivo:
        datum["motivo"] = motivo
    if nota is not None:
        datum["nota"] = bool(nota)
    return datum


def _official_value(row: Mapping[str, Any]) -> tuple[str | None, str, str | None]:
    estado = str(row.get("verification_status") or "sin_dato")
    raw = row.get("indicator_value")
    if raw is not None and estado != "not_verified":
        try:
            dec = to_decimal(raw, allow_none=False)
            assert dec is not None
            return pct_str(dec), estado, None
        except PublicHealthError:
            pass
    return None, estado, motivo_from_reason(estado, row.get("status_reason"))


def capital_datum(row: Mapping[str, Any], origen: str = "publicado") -> dict[str, Any]:
    valor, estado, motivo = _official_value(row)
    return _base_datum(
        cast(str, parse_period(row["period_end"])),
        valor,
        estado,
        pub_date(row.get("published_at"), origen),
        URL_CNBV,
        archivo=_archivo(row),
        motivo=motivo,
        nota=has_footnote(str(row.get("subject_label") or "")),
    )


def utilidad_datum(row: Mapping[str, Any], origen: str = "publicado") -> dict[str, Any]:
    estado = str(row.get("verification_status") or "sin_dato")
    raw = row.get("indicator_value")
    valor = None
    motivo = None
    if raw is not None and estado != "not_verified":
        valor = money_str(cast(Decimal, to_decimal(raw, allow_none=False)))
    else:
        motivo = motivo_from_reason(estado, row.get("status_reason"))
    return _base_datum(
        cast(str, parse_period(row["period_end"])),
        valor,
        estado,
        pub_date(row.get("published_at"), origen),
        URL_CNBV,
        archivo=_archivo(row),
        motivo=motivo,
    )


def _sofipo_morosidad_value(
    perf_row: Mapping[str, Any], past_row: Mapping[str, Any]
) -> tuple[str | None, str]:
    for row in (past_row, perf_row):
        if row.get("verification_status") == "not_verified":
            return None, "not_verified"
    for row in (past_row, perf_row):
        if row.get("verification_status") == "not_available":
            return None, "not_available"
    if perf_row.get("indicator_value") is None or past_row.get("indicator_value") is None:
        return None, "sin_dato"
    perf = to_decimal(perf_row.get("indicator_value"), allow_none=False)
    past = to_decimal(past_row.get("indicator_value"), allow_none=False)
    assert perf is not None and past is not None
    total = perf + past
    if total <= 0:
        return None, "sin_dato"
    return pct_str(past / total * HUNDRED), "calculado"


def sofipo_morosidad_datum(
    perf_row: Mapping[str, Any],
    past_row: Mapping[str, Any],
    origen: str = "publicado",
) -> dict[str, Any]:
    valor, estado = _sofipo_morosidad_value(perf_row, past_row)
    motivo = None
    if valor is None:
        if estado == "not_verified":
            motivo = "La CNBV publicó un número, pero no pudimos comprobarlo"
        elif estado == "not_available":
            row = past_row if past_row.get("verification_status") == estado else perf_row
            motivo = motivo_from_reason(estado, row.get("status_reason"))
        else:
            motivo = "Sin cartera reportada en la CNBV"
    published = [pub_date(row.get("published_at"), origen) for row in (past_row, perf_row)]
    published_dates = [item for item in published if item]
    archivo = _archivo(past_row) or _archivo(perf_row)
    return _base_datum(
        cast(str, parse_period(past_row["period_end"])),
        valor,
        estado,
        max(published_dates) if published_dates else None,
        URL_CNBV,
        calculo=SOFIPO_MOROSIDAD_CALC,
        archivo=archivo,
        motivo=motivo,
    )


def _sofipo_morosidad_series(
    code: str, indicators: Mapping[str, Any]
) -> tuple[dict[str, tuple[dict[str, Any], dict[str, Any]]], str | None]:
    perf = indicators.get("sofipo_performing_loans", {}).get(code, {})
    past = indicators.get("sofipo_past_due_loans", {}).get(code, {})
    common = sorted(set(perf) & set(past))
    return {period: (perf[period], past[period]) for period in common}, (
        common[-1] if common else None
    )


def _metric_series(metrics: Mapping[str, Any], metric: str) -> dict[str, dict[str, dict[str, Any]]]:
    return cast(dict[str, dict[str, dict[str, Any]]], metrics.get(metric, {}))


def _latest_period(series: Mapping[str, Any]) -> str | None:
    return max(series) if series else None


def _global_latest_period(metrics: Mapping[str, Any], metric: str) -> str | None:
    periods = [period for series in _metric_series(metrics, metric).values() for period in series]
    return max(periods) if periods else None


def metric_datum(
    metrics: Mapping[str, Any],
    metric: str,
    code: str,
    origen: str,
    *,
    fallback_period: str | None,
    calculo: str | None,
) -> dict[str, Any]:
    series = _metric_series(metrics, metric).get(code, {})
    latest = _latest_period(series)
    if latest is None:
        return _base_datum(
            fallback_period or "",
            None,
            "sin_dato",
            None,
            URL_METRICAS,
            calculo=calculo,
            motivo=(
                "Sin dato en la CNBV"
                if metric == "delinquency_ratio"
                else "Faltan meses: se necesitan 12 para calcularlo"
            ),
        )
    row = series[latest]
    raw = row.get("metric_value")
    if row.get("base_chica"):
        return _base_datum(
            latest,
            None,
            "base_chica",
            pub_date(row.get("published_at"), origen),
            URL_METRICAS,
            calculo=calculo,
            motivo=SMALL_BASE_REASON[metric],
        )
    if raw is None:
        return _base_datum(
            latest,
            None,
            "sin_dato",
            pub_date(row.get("published_at"), origen),
            URL_METRICAS,
            calculo=calculo,
            motivo="Sin dato en la CNBV",
        )
    valor = ratio_to_pct_str(cast(Decimal, to_decimal(raw, allow_none=False)))
    return _base_datum(
        latest,
        valor,
        "calculado",
        pub_date(row.get("published_at"), origen),
        URL_METRICAS,
        calculo=calculo,
    )


def _hist_entry_bank_metric(series: Mapping[str, Any], period: str) -> dict[str, Any]:
    row = series.get(period)
    if row is not None and row.get("base_chica"):
        return {"periodo": period, "valor": None, "estado": "base_chica"}
    if row is None or row.get("metric_value") is None:
        return {"periodo": period, "valor": None, "estado": "sin_dato"}
    return {
        "periodo": period,
        "valor": ratio_to_pct_str(cast(Decimal, to_decimal(row["metric_value"], allow_none=False))),
        "estado": "calculado",
    }


def _hist_entry_capital(
    row: Mapping[str, Any] | None, period: str, current_label: str
) -> dict[str, Any]:
    if row is None:
        return {"periodo": period, "valor": None, "estado": "sin_dato"}
    valor, estado, _ = _official_value(row)
    entry: dict[str, Any] = {"periodo": period, "valor": valor, "estado": estado}
    month_label = clean_label(str(row.get("subject_label") or ""))
    if month_label and not same_name(month_label, current_label):
        entry["nombre"] = month_label
    return entry


def _hist_entry_sofipo_morosidad(
    series: Mapping[str, tuple[dict[str, Any], dict[str, Any]]], period: str
) -> dict[str, Any]:
    pair = series.get(period)
    if pair is None:
        return {"periodo": period, "valor": None, "estado": "sin_dato"}
    valor, estado = _sofipo_morosidad_value(pair[0], pair[1])
    return {"periodo": period, "valor": valor, "estado": estado}


def group_metrics(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    wanted = set(METRIC_CODES)
    for raw_row in rows:
        row = dict(raw_row)
        metric = row.get("metric_code")
        code = row.get("institution_code")
        if metric not in wanted or not code:
            continue
        period = cast(str, parse_period(row.get("period_end")))
        result[str(metric)][str(code)][period] = row
    return result


def base_is_small(metric: str, inputs: Any) -> bool:
    roles, divisor = BASE_ROLES[metric]
    if not isinstance(inputs, list):
        raise PublicHealthError(f"{metric}: faltan los datos de la base")
    values: dict[str, Decimal] = {}
    for item in inputs:
        role = item.get("role") if isinstance(item, dict) else None
        if role not in roles:
            continue
        if role in values:
            raise PublicHealthError(f"{metric}: base repetida {role}")
        if item.get("unit_code") != MINIMUM_BASE_UNIT:
            raise PublicHealthError(f"{metric}: unidad inesperada en {role}")
        value = to_decimal(item.get("value"), allow_none=False)
        assert value is not None
        values[str(role)] = value
    if set(values) != set(roles):
        raise PublicHealthError(f"{metric}: base incompleta")
    return sum(values.values(), Decimal(0)) < MINIMUM_BASE * divisor


def mark_small_bases(
    rows: Sequence[Mapping[str, Any]], base_rows: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    small = {
        (
            str(base["metric_code"]),
            str(base["institution_code"]),
            cast(str, parse_period(base["period_end"])),
        ): base_is_small(str(base["metric_code"]), base.get("inputs"))
        for base in base_rows
    }
    normalized_rows: list[dict[str, Any]] = []
    for raw_row in rows:
        row = dict(raw_row)
        row["period_end"] = cast(str, parse_period(row["period_end"]))
        normalized_rows.append(row)
    latest: dict[tuple[str, str], str] = {}
    for row in normalized_rows:
        key = (str(row["metric_code"]), str(row["institution_code"]))
        latest[key] = max(latest.get(key, ""), str(row["period_end"]))
    result: list[dict[str, Any]] = []
    for row in normalized_rows:
        key3 = (
            str(row["metric_code"]),
            str(row["institution_code"]),
            str(row["period_end"]),
        )
        key2 = key3[:2]
        shown = row["metric_code"] == "delinquency_ratio" or latest[key2] == key3[2]
        if row.get("metric_value") is not None and shown and key3 not in small:
            raise PublicHealthError(f"{key3[0]} de {key3[1]} en {key3[2]}: falta la base")
        result.append({**row, "base_chica": small.get(key3, False)})
    return result


def group_official(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    result: dict[str, dict[str, dict[str, dict[str, Any]]]] = defaultdict(lambda: defaultdict(dict))
    wanted = set(INDICATOR_CODES)
    for raw_row in rows:
        row = dict(raw_row)
        indicator = row.get("indicator_code")
        code = row.get("subject_code")
        if indicator not in wanted or not code:
            continue
        period = cast(str, parse_period(row.get("period_end")))
        result[str(indicator)][str(code)][period] = row
    return result


def _newest_global(indicators: Mapping[str, Any], indicator: str) -> str | None:
    periods = [period for series in indicators.get(indicator, {}).values() for period in series]
    return max(periods) if periods else None


def _codes_in_period(indicators: Mapping[str, Any], indicator: str, period: str) -> list[str]:
    return sorted(
        code for code, series in indicators.get(indicator, {}).items() if period in series
    )


def _null_utilidad_datum(fallback_period: str | None) -> dict[str, Any]:
    return _base_datum(
        fallback_period or "",
        None,
        "sin_dato",
        None,
        URL_CNBV,
        motivo="Sin dato en la CNBV",
    )


def _null_morosidad_datum(fallback_period: str | None) -> dict[str, Any]:
    return _base_datum(
        fallback_period or "",
        None,
        "sin_dato",
        None,
        URL_CNBV,
        calculo=SOFIPO_MOROSIDAD_CALC,
        motivo="Sin dato en la CNBV",
    )


def build_payload(
    metrics_rows: Sequence[Mapping[str, Any]],
    official_rows: Sequence[Mapping[str, Any]] | None,
    *,
    generated_on: date | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build the health document from rows shaped like the two public tables."""
    origen = "publicado"
    generated = (
        generated_on if generated_on is not None else mexico_city_date(now or datetime.now(UTC))
    )
    if isinstance(generated, str):
        parse_period(generated)
        generado = generated
    else:
        generado = generated.isoformat()

    metrics = group_metrics(metrics_rows)
    all_metric_periods = [
        period for series in metrics.values() for by_code in series.values() for period in by_code
    ]
    metrics_newest = max(all_metric_periods) if all_metric_periods else None
    delinq_fallback = _global_latest_period(metrics, "delinquency_ratio") or metrics_newest
    roa_fallback = _global_latest_period(metrics, "return_on_assets") or metrics_newest
    roe_fallback = _global_latest_period(metrics, "return_on_equity") or metrics_newest

    instituciones: list[dict[str, Any]] = []
    historias: dict[str, dict[str, list[dict[str, Any]]]] = {}

    if official_rows is None:
        codes = sorted(
            {
                code
                for by_code in metrics.values()
                for code, series in by_code.items()
                if metrics_newest in series
            }
            - {"banca_multiple_total"}
        )
        for code in codes:
            latest_label = ""
            latest_label_period = ""
            for metric in METRIC_CODES:
                series = _metric_series(metrics, metric).get(code, {})
                if not series:
                    continue
                period = max(series)
                if period >= latest_label_period:
                    latest_label_period = period
                    latest_label = str(series[period].get("institution_label") or "")
            cleaned = clean_label(latest_label)
            delinq_series = _metric_series(metrics, "delinquency_ratio").get(code, {})
            anchor = _latest_period(delinq_series) or delinq_fallback
            morosidad_hist = (
                [_hist_entry_bank_metric(delinq_series, period) for period in last_n_months(anchor)]
                if anchor
                else []
            )
            instituciones.append(
                {
                    "id": code,
                    "tipo": "banco",
                    "nombre": cleaned,
                    "nombre_cnbv": cleaned,
                    "nombre_legal": None,
                    "capital": None,
                    "categoria": None,
                    "morosidad": metric_datum(
                        metrics,
                        "delinquency_ratio",
                        code,
                        origen,
                        fallback_period=delinq_fallback,
                        calculo=BANK_MOROSIDAD_CALC,
                    ),
                    "roa": metric_datum(
                        metrics,
                        "return_on_assets",
                        code,
                        origen,
                        fallback_period=roa_fallback,
                        calculo=ROA_CALC,
                    ),
                    "roe": metric_datum(
                        metrics,
                        "return_on_equity",
                        code,
                        origen,
                        fallback_period=roe_fallback,
                        calculo=ROE_CALC,
                    ),
                    "utilidad": None,
                }
            )
            historias[code] = {"capital": [], "morosidad": morosidad_hist}
    else:
        indicators = group_official(official_rows)

        bank_latest = _newest_global(indicators, "bank_icap")
        bank_codes = (
            [
                code
                for code in _codes_in_period(indicators, "bank_icap", bank_latest)
                if code != "banca_multiple_total"
            ]
            if bank_latest
            else []
        )
        bank_latest_key = cast(str, bank_latest)
        for code in bank_codes:
            row = indicators["bank_icap"][code][bank_latest_key]
            raw_label = str(row.get("subject_label") or "")
            cleaned = clean_label(raw_label)
            delinq_series = _metric_series(metrics, "delinquency_ratio").get(code, {})
            anchor = _latest_period(delinq_series) or delinq_fallback
            morosidad_hist = (
                [_hist_entry_bank_metric(delinq_series, period) for period in last_n_months(anchor)]
                if anchor
                else []
            )
            capital_hist = [
                _hist_entry_capital(indicators["bank_icap"][code].get(period), period, cleaned)
                for period in last_n_months(bank_latest_key)
            ]
            instituciones.append(
                {
                    "id": code,
                    "tipo": "banco",
                    "nombre": cleaned,
                    "nombre_cnbv": cleaned,
                    "nombre_legal": None,
                    "capital": capital_datum(row, origen),
                    "categoria": (
                        None if row.get("category") is None else str(row.get("category"))
                    ),
                    "morosidad": metric_datum(
                        metrics,
                        "delinquency_ratio",
                        code,
                        origen,
                        fallback_period=delinq_fallback,
                        calculo=BANK_MOROSIDAD_CALC,
                    ),
                    "roa": metric_datum(
                        metrics,
                        "return_on_assets",
                        code,
                        origen,
                        fallback_period=roa_fallback,
                        calculo=ROA_CALC,
                    ),
                    "roe": metric_datum(
                        metrics,
                        "return_on_equity",
                        code,
                        origen,
                        fallback_period=roe_fallback,
                        calculo=ROE_CALC,
                    ),
                    "utilidad": None,
                }
            )
            historias[code] = {"capital": capital_hist, "morosidad": morosidad_hist}

        sofipo_latest = _newest_global(indicators, "sofipo_nicap")
        sofipo_codes = (
            _codes_in_period(indicators, "sofipo_nicap", sofipo_latest) if sofipo_latest else []
        )
        loan_common_periods: list[str] = []
        for code in indicators.get("sofipo_nicap", {}):
            common_series, _ = _sofipo_morosidad_series(code, indicators)
            loan_common_periods.extend(common_series.keys())
        loans_fallback = max(loan_common_periods) if loan_common_periods else sofipo_latest
        income_fallback = _newest_global(indicators, "sofipo_net_income_ytd") or sofipo_latest

        sofipo_latest_key = cast(str, sofipo_latest)
        for code in sofipo_codes:
            institution_id = f"sofipo-{code}"
            row = indicators["sofipo_nicap"][code][sofipo_latest_key]
            raw_label = str(row.get("subject_label") or "")
            cleaned = clean_label(raw_label)
            capital_hist = [
                _hist_entry_capital(indicators["sofipo_nicap"][code].get(period), period, cleaned)
                for period in last_n_months(sofipo_latest_key)
            ]
            loan_series, loan_anchor = _sofipo_morosidad_series(code, indicators)
            if loan_anchor is None:
                morosidad_hist = (
                    [
                        {"periodo": period, "valor": None, "estado": "sin_dato"}
                        for period in last_n_months(loans_fallback)
                    ]
                    if loans_fallback
                    else []
                )
                morosidad = _null_morosidad_datum(loans_fallback)
            else:
                morosidad_hist = [
                    _hist_entry_sofipo_morosidad(loan_series, period)
                    for period in last_n_months(loan_anchor)
                ]
                perf_row, past_row = loan_series[loan_anchor]
                morosidad = sofipo_morosidad_datum(perf_row, past_row, origen)
            income_series = indicators.get("sofipo_net_income_ytd", {}).get(code, {})
            income_period = _latest_period(income_series)
            if income_period is None:
                utilidad = _null_utilidad_datum(income_fallback)
            else:
                utilidad = utilidad_datum(income_series[income_period], origen)
            instituciones.append(
                {
                    "id": institution_id,
                    "tipo": "sofipo",
                    "nombre": cleaned,
                    "nombre_cnbv": cleaned,
                    "nombre_legal": None,
                    "capital": capital_datum(row, origen),
                    "categoria": (
                        None if row.get("category") is None else str(row.get("category"))
                    ),
                    "morosidad": morosidad,
                    "roa": None,
                    "roe": None,
                    "utilidad": utilidad,
                }
            )
            historias[institution_id] = {
                "capital": capital_hist,
                "morosidad": morosidad_hist,
            }

    instituciones.sort(key=lambda item: (normalize_name(item["nombre"]), item["id"]))
    historia = {key: historias[key] for key in sorted(historias)}
    return {
        "version": 1,
        "generado": generado,
        "instituciones": instituciones,
        "historia": historia,
        "arrastradas": [],
        "avisos": [],
    }


def _validate_datum(value: object, where: str, *, allow_none: bool = False) -> None:
    if value is None:
        if allow_none:
            return
        raise PublicHealthError(f"{where}: dato nulo no permitido")
    datum = mapping(value, where)
    missing = sorted(set(DATUM_REQUIRED_KEYS) - set(datum))
    extra = sorted(set(datum) - set(DATUM_KEYS))
    if missing or extra:
        details: list[str] = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unexpected " + ", ".join(extra))
        raise PublicHealthError(f"{where}: invalid keys ({'; '.join(details)})")
    parse_iso_date(datum["periodo"], f"{where}: periodo")
    text(datum, "estado", where, max_length=MAX_HEALTH_TEXT_LENGTH)
    if datum["publicado"] is not None:
        parse_iso_date(datum["publicado"], f"{where}: publicado")
    text(datum, "fuente", where, max_length=MAX_HEALTH_TEXT_LENGTH)
    text(datum, "url", where, max_length=MAX_HEALTH_TEXT_LENGTH)
    _validate_optional_text(datum, "calculo", where)
    _validate_optional_text(datum, "archivo", where)
    _validate_optional_text(datum, "motivo", where)
    if "nota" in datum and not isinstance(datum["nota"], bool):
        raise PublicHealthError(f"{where}: nota must be boolean")
    raw = datum["valor"]
    if raw is not None:
        _validate_decimal_text(raw, f"{where}: valor")
    elif "motivo" in datum:
        text(datum, "motivo", where, max_length=MAX_HEALTH_TEXT_LENGTH)


def _validate_optional_text(datum: dict[str, object], key: str, where: str) -> None:
    if key not in datum:
        return
    value = datum[key]
    if value is None:
        raise PublicHealthError(f"{where}: {key} must be non-empty text")
    if not isinstance(value, str) or not value.strip():
        raise PublicHealthError(f"{where}: {key} must be non-empty text")
    if len(value) > MAX_HEALTH_TEXT_LENGTH:
        raise PublicHealthError(
            f"{where}: {key} is too long ({len(value)} > {MAX_HEALTH_TEXT_LENGTH} characters)"
        )


def _validate_decimal_text(raw: object, where: str) -> Decimal:
    if not isinstance(raw, str):
        raise PublicHealthError(f"{where}: must be an exact decimal string")
    if len(raw) > MAX_HEALTH_DECIMAL_LENGTH:
        raise PublicHealthError(f"{where}: decimal string is too long")
    holder: dict[str, object] = {"valor": raw}
    try:
        number = _shared_decimal(
            holder,
            "valor",
            where,
            pattern=_DECIMAL_RE,
            allow_null=False,
        )
    except PublicDataError as error:
        raise PublicHealthError(str(error)) from None
    assert number is not None
    return number


def _validate_history_entry(entry_value: object, where: str) -> None:
    entry = mapping(entry_value, where)
    missing = sorted({"periodo", "valor", "estado"} - set(entry))
    extra = sorted(set(entry) - set(HISTORY_ENTRY_KEYS))
    if missing or extra:
        details: list[str] = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unexpected " + ", ".join(extra))
        raise PublicHealthError(f"{where}: invalid keys ({'; '.join(details)})")
    parse_iso_date(entry["periodo"], f"{where}: periodo")
    text(entry, "estado", where, max_length=MAX_HEALTH_TEXT_LENGTH)
    if entry.get("valor") is not None:
        _validate_decimal_text(entry["valor"], f"{where}: valor")
    _validate_optional_text(entry, "nombre", where)


def validate_health_payload(payload: object, *, label: str = "salud.json") -> dict[str, Any]:
    """Validate the strict public salud.json contract.V."""
    root = mapping(payload, label)
    exact_keys(root, HEALTH_TOP_KEYS, label)
    if type(root["version"]) is not int or root["version"] != 1:
        raise PublicHealthError(f"{label}: version must be 1")
    parse_iso_date(root["generado"], f"{label}: generado")
    institutions = list_value(root["instituciones"], f"{label}: instituciones")
    raw_history = mapping(root["historia"], f"{label}: historia")
    raw_carried = list_value(root["arrastradas"], f"{label}: arrastradas")
    raw_notices = list_value(root["avisos"], f"{label}: avisos")

    seen: set[str] = set()
    for index, raw in enumerate(institutions, start=1):
        where = f"{label}: instituciones[{index}]"
        inst = mapping(raw, where)
        exact_keys(inst, INSTITUTION_KEYS, where)
        inst_id = text(inst, "id", where, max_length=MAX_HEALTH_ID_LENGTH)
        assert inst_id is not None
        if _ID_RE.fullmatch(inst_id) is None:
            raise PublicHealthError(f"{where}: invalid id {inst_id!r}")
        if inst_id in seen:
            raise PublicHealthError(f"{where}: duplicate id {inst_id!r}")
        seen.add(inst_id)
        if inst["tipo"] not in ("banco", "sofipo"):
            raise PublicHealthError(f"{where}: invalid tipo {inst['tipo']!r}")
        text(inst, "nombre", where, max_length=MAX_HEALTH_TEXT_LENGTH)
        text(inst, "nombre_cnbv", where, max_length=MAX_HEALTH_TEXT_LENGTH)
        if inst["nombre_legal"] is not None:
            raise PublicHealthError(f"{where}: nombre_legal must be null")
        if inst["categoria"] is not None:
            text(inst, "categoria", where, max_length=MAX_HEALTH_TEXT_LENGTH)
        if inst["tipo"] == "banco":
            _validate_datum(inst["capital"], f"{where}.capital", allow_none=True)
            if inst["utilidad"] is not None:
                raise PublicHealthError(f"{where}: utilidad only for SOFIPOs")
            _validate_datum(inst["morosidad"], f"{where}.morosidad")
            _validate_datum(inst["roa"], f"{where}.roa")
            _validate_datum(inst["roe"], f"{where}.roe")
        else:
            _validate_datum(inst["capital"], f"{where}.capital")
            if inst["roa"] is not None or inst["roe"] is not None:
                raise PublicHealthError(f"{where}: ROA/ROE only for banks")
            _validate_datum(inst["morosidad"], f"{where}.morosidad")
            _validate_datum(inst["utilidad"], f"{where}.utilidad")
        capital = inst.get("capital")
        if isinstance(capital, dict) and capital.get("valor") is None and not capital.get("motivo"):
            raise PublicHealthError(f"{where}.capital: missing motivo")
        hist = raw_history.get(inst_id)
        where_hist = f"{label}: historia.{inst_id}"
        if not isinstance(hist, dict):
            raise PublicHealthError(f"{where_hist}: missing historia")
        exact_keys(hist, HISTORY_KEYS, where_hist)
        for key in HISTORY_KEYS:
            entries = list_value(hist[key], f"{where_hist}.{key}")
            if len(entries) > HISTORY_MONTHS:
                raise PublicHealthError(f"{where_hist}.{key}: more than {HISTORY_MONTHS} months")
            for entry_index, entry in enumerate(entries, start=1):
                _validate_history_entry(entry, f"{where_hist}.{key}[{entry_index}]")

    if set(raw_history) != seen:
        raise PublicHealthError(f"{label}: historia must match instituciones")

    carried_seen: set[str] = set()
    for index, raw in enumerate(raw_carried, start=1):
        where = f"{label}: arrastradas[{index}]"
        carried_id = text({"id": raw}, "id", where, max_length=MAX_HEALTH_ID_LENGTH)
        assert carried_id is not None
        if _ID_RE.fullmatch(carried_id) is None:
            raise PublicHealthError(f"{where}: invalid id {carried_id!r}")
        if carried_id in carried_seen:
            raise PublicHealthError(f"{where}: duplicate id {carried_id!r}")
        carried_seen.add(carried_id)
    for index, raw in enumerate(raw_notices, start=1):
        warning = text(
            {"aviso": raw},
            "aviso",
            f"{label}: avisos[{index}]",
            max_length=MAX_HEALTH_TEXT_LENGTH,
        )
        assert warning is not None
    return cast(dict[str, Any], root)


def _institution_map(payload: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(inst["id"]): inst for inst in payload["instituciones"]}


def _datum_ignoring_date(datum: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in datum.items() if key != "publicado"}


def _capital_periods(inst: Mapping[str, Any], history: Mapping[str, Any]) -> set[str]:
    periods: set[str] = set()
    capital = inst.get("capital")
    if isinstance(capital, dict) and capital.get("periodo"):
        periods.add(str(capital["periodo"]))
    for entry in history.get("capital", []):
        if isinstance(entry, dict) and entry.get("periodo"):
            periods.add(str(entry["periodo"]))
    return periods


def _top_two_capital_periods(payload: Mapping[str, Any], kind: str) -> set[str]:
    periods: set[str] = set()
    for inst in payload["instituciones"]:
        if inst.get("tipo") != kind:
            continue
        history = payload["historia"].get(inst["id"], {})
        periods.update(_capital_periods(inst, history))
    ordered = sorted(periods)
    return set(ordered[-2:])


def _infer_recent_capital_ids(
    new_payload: Mapping[str, Any], current_payload: Mapping[str, Any]
) -> dict[str, set[str]]:
    result: dict[str, set[str]] = {}
    for kind in ("banco", "sofipo"):
        top_two = _top_two_capital_periods(new_payload, kind)
        missing_periods = {
            str(inst["id"]): _capital_periods(inst, current_payload["historia"].get(inst["id"], {}))
            for inst in current_payload["instituciones"]
            if inst.get("tipo") == kind and inst["id"] not in _institution_map(new_payload)
        }
        result[kind] = {
            inst_id for inst_id, periods in missing_periods.items() if periods & top_two
        }
    return result


def _wild_capital_change(old_value: str, new_value: str) -> bool:
    old = to_decimal(old_value, allow_none=False)
    new = to_decimal(new_value, allow_none=False)
    assert old is not None and new is not None
    difference = abs(new - old)
    if difference <= WILD_CAPITAL_POINTS:
        return False
    if old == 0:
        return new != 0
    return difference / abs(old) > WILD_CAPITAL_RATIO


def _set_headline_capital(
    new_item: dict[str, Any], old_item: Mapping[str, Any], entries: list[dict[str, Any]]
) -> None:
    """Show the newest month that has a publishable value, not an outdated copy."""
    old_capital = cast(dict[str, Any], old_item["capital"])
    with_value = [entry for entry in entries if entry.get("valor") is not None]
    newest = max(with_value, key=lambda entry: str(entry["periodo"]), default=None)
    if (
        newest is None
        or str(newest["periodo"]) < str(old_capital["periodo"])
        or (newest["periodo"], newest["valor"]) == (old_capital["periodo"], old_capital["valor"])
    ):
        new_item["capital"] = deepcopy(old_capital)
        new_item["categoria"] = old_item.get("categoria")
        return
    # The history has no file name, date, or category for that month, so none is claimed.
    new_item["capital"] = {
        "valor": newest["valor"],
        "periodo": newest["periodo"],
        "estado": newest["estado"],
        "publicado": None,
        "fuente": old_capital["fuente"],
        "url": old_capital["url"],
    }
    new_item["categoria"] = None


def _hold_unconfirmed_capital(
    inst_id: str,
    new_item: dict[str, Any],
    old_item: Mapping[str, Any],
    new_history: dict[str, Any],
    old_history: Mapping[str, Any],
) -> str | None:
    """Do not publish a large capital jump until two official files show it.

    Every month is compared with the last month that two files confirm. A value that is already
    public is never taken back here.
    """
    published = {str(entry["periodo"]): entry for entry in old_history.get("capital", [])}
    old_capital = old_item.get("capital")
    baseline = None
    if isinstance(old_capital, dict) and old_capital.get("valor") is not None:
        baseline = str(old_capital["valor"])
        published.setdefault(str(old_capital["periodo"]), old_capital)
    confirmed: str | None = None
    held: dict[str, str] = {}
    entries = []
    for entry in new_history.get("capital", []):
        value, period = entry.get("valor"), str(entry["periodo"])
        old_entry = published.get(period)
        reference = confirmed or baseline
        if value is not None and entry.get("estado") != "single_file":
            confirmed = str(value)
        elif (
            value is not None
            and reference is not None
            and (old_entry is None or old_entry.get("valor") != value)
            and _wild_capital_change(reference, str(value))
        ):
            held[period] = f"cambio de {reference} a {value} en {period}"
            keep = old_entry is not None and old_entry.get("valor") is not None
            entry = (
                {key: old_entry[key] for key in HISTORY_ENTRY_KEYS if key in old_entry}
                if keep and old_entry is not None
                else {"periodo": period, "valor": None, "estado": "not_verified"}
            )
        entries.append(entry)
    if not held:
        return None
    new_history["capital"] = entries
    new_capital = new_item.get("capital")
    if (
        isinstance(new_capital, dict)
        and isinstance(old_capital, dict)
        and str(new_capital.get("periodo")) in held
    ):
        _set_headline_capital(new_item, old_item, entries)
    return f"capital de {inst_id} retenido: un solo archivo, {'; '.join(held.values())}"


def compute_change_records(
    new_payload: Mapping[str, Any],
    current_payload: Mapping[str, Any],
    *,
    detectado: str | date | None = None,
) -> list[dict[str, Any]]:
    """List published values whose value changed between current and new."""
    detected = detectado if detectado is not None else str(new_payload.get("generado", ""))
    if isinstance(detected, date):
        detected = detected.isoformat()
    current_inst = _institution_map(current_payload)
    new_inst = _institution_map(new_payload)
    records: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str, str | None, str | None]] = set()

    def add(
        inst_id: str,
        field: str,
        period: str,
        before: object,
        after: object,
    ) -> None:
        before_text = None if before is None else str(before)
        after_text = None if after is None else str(after)
        marker = (inst_id, field, period, before_text, after_text)
        if marker in seen:
            return
        seen.add(marker)
        records.append(
            {
                "detectado": detected,
                "id": inst_id,
                "campo": field,
                "periodo": period,
                "antes": before_text,
                "ahora": after_text,
            }
        )

    for inst_id in sorted(set(current_inst) & set(new_inst)):
        old = current_inst[inst_id]
        new = new_inst[inst_id]
        for field in INSTITUTION_DATUM_FIELDS:
            old_datum = old.get(field)
            new_datum = new.get(field)
            if not isinstance(old_datum, dict) or not isinstance(new_datum, dict):
                continue
            old_period = str(old_datum.get("periodo") or "")
            new_period = str(new_datum.get("periodo") or "")
            if (
                old_period
                and old_period == new_period
                and old_datum.get("valor") != new_datum.get("valor")
            ):
                add(
                    inst_id,
                    field,
                    old_period,
                    old_datum.get("valor"),
                    new_datum.get("valor"),
                )
        old_history = current_payload["historia"].get(inst_id, {})
        new_history = new_payload["historia"].get(inst_id, {})
        for field in HISTORY_KEYS:
            old_by_period = {
                str(entry["periodo"]): entry.get("valor") for entry in old_history.get(field, [])
            }
            new_by_period = {
                str(entry["periodo"]): entry.get("valor") for entry in new_history.get(field, [])
            }
            for period in sorted(set(old_by_period) & set(new_by_period)):
                if old_by_period[period] != new_by_period[period]:
                    add(
                        inst_id,
                        field,
                        period,
                        old_by_period[period],
                        new_by_period[period],
                    )
    records.sort(key=lambda item: (item["id"], item["campo"], item["periodo"]))
    return records


def _keep_disputed_capital(
    inst_id: str,
    new_item: dict[str, Any],
    old_item: Mapping[str, Any],
    new_history: dict[str, Any],
    old_history: Mapping[str, Any],
) -> list[str]:
    """Keep the published capital where two official files now disagree."""
    published = {str(entry["periodo"]): entry for entry in old_history.get("capital", [])}
    notes: list[str] = []
    entries = []
    for entry in new_history.get("capital", []):
        old_entry = published.get(str(entry["periodo"]))
        if (
            entry.get("estado") == "not_verified"
            and old_entry is not None
            and old_entry.get("valor") is not None
        ):
            entry = deepcopy(old_entry)
            notes.append(f"capital de {inst_id} en {entry['periodo']}: archivos distintos")
        entries.append(entry)
    new_history["capital"] = entries
    new_capital, old_capital = new_item.get("capital"), old_item.get("capital")
    if (
        isinstance(new_capital, dict)
        and isinstance(old_capital, dict)
        and new_capital.get("estado") == "not_verified"
        and old_capital.get("valor") is not None
    ):
        _set_headline_capital(new_item, old_item, entries)
        note = f"capital de {inst_id} en {new_capital.get('periodo')}: archivos distintos"
        if note not in notes:
            notes.append(note)
    return notes


def merge_with_current(
    new_payload: Mapping[str, Any],
    current_payload: Mapping[str, Any],
    *,
    recent_capital_ids: Mapping[str, set[str]] | None = None,
    detectado: str | date | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Merge a new payload over the currently published file."""
    merged = deepcopy(dict(new_payload))
    new_inst = _institution_map(merged)
    current_inst = _institution_map(current_payload)
    new_history = cast(dict[str, dict[str, Any]], merged["historia"])
    current_history = current_payload["historia"]

    # Keep the published date when a datum equals the published one except for the date.
    for inst_id in sorted(set(new_inst) & set(current_inst)):
        for field in INSTITUTION_DATUM_FIELDS:
            old_datum = current_inst[inst_id].get(field)
            new_datum = new_inst[inst_id].get(field)
            if (
                isinstance(old_datum, dict)
                and isinstance(new_datum, dict)
                and _datum_ignoring_date(old_datum) == _datum_ignoring_date(new_datum)
            ):
                new_inst[inst_id][field]["publicado"] = old_datum.get("publicado")

    recent = (
        {kind: set(ids) for kind, ids in recent_capital_ids.items()}
        if recent_capital_ids is not None
        else _infer_recent_capital_ids(merged, current_payload)
    )
    carried: list[str] = []
    for old_inst in current_payload["instituciones"]:
        inst_id = str(old_inst["id"])
        if inst_id in new_inst:
            continue
        kind = str(old_inst.get("tipo"))
        if inst_id in recent.get(kind, set()):
            new_inst[inst_id] = deepcopy(old_inst)
            new_history[inst_id] = deepcopy(current_history[inst_id])
            carried.append(inst_id)

    avisos = list(merged.get("avisos", []))
    for inst_id in sorted(set(new_inst) & set(current_inst)):
        if new_inst[inst_id].get("tipo") == "banco":
            avisos.extend(
                _keep_disputed_capital(
                    inst_id,
                    new_inst[inst_id],
                    current_inst[inst_id],
                    new_history[inst_id],
                    current_history[inst_id],
                )
            )
    for inst_id in sorted(set(new_inst) & set(current_inst)):
        if new_inst[inst_id].get("tipo") != "banco" or inst_id in carried:
            continue
        note = _hold_unconfirmed_capital(
            inst_id,
            new_inst[inst_id],
            current_inst[inst_id],
            new_history[inst_id],
            current_history[inst_id],
        )
        if note is not None:
            avisos.append(note)

    held = [note for note in avisos if " retenido: " in note]
    if len(held) > MAX_HELD_BANKS:
        raise PublicHealthError(
            f"{len(held)} bank capital values changed too much at once (limit {MAX_HELD_BANKS}): "
            + "; ".join(held[:3])
        )

    merged["instituciones"] = sorted(
        new_inst.values(),
        key=lambda item: (normalize_name(item["nombre"]), item["id"]),
    )
    merged["historia"] = {key: new_history[key] for key in sorted(new_history)}
    merged["arrastradas"] = sorted(set(carried))
    merged["avisos"] = avisos
    changes = compute_change_records(merged, current_payload, detectado=detectado)
    return merged, changes


def _extract_values(payload: Mapping[str, Any]) -> dict[tuple[str, str, str], str | None]:
    values: dict[tuple[str, str, str], str | None] = {}
    for inst_id, history in payload["historia"].items():
        for field in HISTORY_KEYS:
            for entry in history.get(field, []):
                values[(str(inst_id), field, str(entry["periodo"]))] = cast(
                    str | None, entry.get("valor")
                )
    for inst in payload["instituciones"]:
        inst_id = str(inst["id"])
        for field in INSTITUTION_DATUM_FIELDS:
            datum = inst.get(field)
            if isinstance(datum, dict):
                values[(inst_id, field, str(datum["periodo"]))] = cast(
                    str | None, datum.get("valor")
                )
    return values


def _month_before(period: str) -> str:
    parsed = date.fromisoformat(period)
    year, month = add_month(parsed.year, parsed.month, -1)
    return month_end(year, month)


def _bank_series(payload: Mapping[str, Any], field: str) -> dict[str, dict[str, Decimal]]:
    result: dict[str, dict[str, Decimal]] = defaultdict(dict)
    for inst in payload["instituciones"]:
        if inst.get("tipo") != "banco":
            continue
        inst_id = str(inst["id"])
        history = payload["historia"].get(inst_id, {})
        for entry in history.get(field, []):
            if entry.get("valor") is None:
                continue
            result[inst_id][str(entry["periodo"])] = cast(
                Decimal, to_decimal(entry["valor"], allow_none=False)
            )
        datum = inst.get(field)
        if isinstance(datum, dict) and datum.get("valor") is not None:
            result[inst_id][str(datum["periodo"])] = cast(
                Decimal, to_decimal(datum["valor"], allow_none=False)
            )
    return result


def _median_absolute_change(series: Mapping[str, Mapping[str, Decimal]]) -> Decimal | None:
    periods = {period for by_period in series.values() for period in by_period}
    if not periods:
        return None
    latest = max(periods)
    previous = _month_before(latest)
    differences: list[Decimal] = []
    for by_period in series.values():
        if latest in by_period and previous in by_period:
            differences.append(abs(by_period[latest] - by_period[previous]))
    if not differences:
        return None
    ordered = sorted(differences)
    middle = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / Decimal(2)


def _latest_series_period(series: Mapping[str, Mapping[str, Decimal]]) -> str | None:
    periods = {period for by_period in series.values() for period in by_period}
    return max(periods) if periods else None


def _field_decimal(inst: Mapping[str, Any], field: str) -> Decimal | None:
    datum = inst.get(field)
    if not isinstance(datum, dict) or datum.get("valor") is None:
        return None
    return to_decimal(datum["valor"], allow_none=False)


def _check_lost_values(
    kind: str,
    field: str,
    new_payload: Mapping[str, Any],
    current_payload: Mapping[str, Any],
) -> None:
    """Block when many institutions that show a number today would show none."""
    new_inst = _institution_map(new_payload)
    shown = [
        str(inst["id"])
        for inst in current_payload["instituciones"]
        if inst["tipo"] == kind and _field_decimal(inst, field) is not None
    ]
    lost = [
        inst_id
        for inst_id in shown
        if inst_id in new_inst and _field_decimal(new_inst[inst_id], field) is None
    ]
    if len(lost) >= MIN_REVISED_TO_BLOCK and (
        Decimal(len(lost)) / Decimal(len(shown)) > MAX_NEW_NULL_SHARE
    ):
        raise PublicHealthError(
            f"{kind} {field}: {len(lost)} of {len(shown)} current values would be lost "
            f"(more than {int(MAX_NEW_NULL_SHARE * 100)}%)"
        )


def _check_group_changes(
    label: str,
    keys: list[tuple[str, str, str]],
    current_values: Mapping[tuple[str, str, str], str | None],
    new_values: Mapping[tuple[str, str, str], str | None],
    accept_revisions: bool,
) -> None:
    """Block when many published values of one kind and field are corrected at once."""
    numbers = [key for key in keys if current_values[key] is not None]
    overlapping = [key for key in numbers if key in new_values]
    revised = sum(
        1
        for key in overlapping
        if to_decimal(current_values[key]) != to_decimal(new_values[key])
    )
    if (
        revised >= MIN_REVISED_TO_BLOCK
        and Decimal(revised) / Decimal(len(overlapping)) > MAX_REVISED_SHARE
        and not accept_revisions
    ):
        raise PublicHealthError(
            f"{label}: {revised} of {len(overlapping)} published values were revised; "
            "review and use --accept-revisions"
        )


def _check_disputed_banks(payload: Mapping[str, Any]) -> None:
    """Many banks that differ between the two files at once suggest a misread file."""
    notes = set(payload["avisos"])
    for period in sorted(_top_two_capital_periods(payload, "banco")):
        disputed = [
            str(inst["id"])
            for inst in payload["instituciones"]
            if inst["tipo"] == "banco"
            and (
                f"capital de {inst['id']} en {period}: archivos distintos" in notes
                or any(
                    entry["periodo"] == period and entry["estado"] == "not_verified"
                    for entry in payload["historia"][inst["id"]]["capital"]
                )
            )
        ]
        if len(disputed) > MAX_DISPUTED_BANKS:
            raise PublicHealthError(
                f"the official files disagree on {len(disputed)} banks in {period} "
                f"(limit {MAX_DISPUTED_BANKS}); review and use --accept-revisions"
            )


def check_health_payload(
    new_payload: dict[str, Any],
    current_payload: dict[str, Any] | None,
    *,
    accept_revisions: bool = False,
    today: date | None = None,
) -> None:
    """Apply the publication rules to a validated new file."""
    today_value = mexico_city_date(datetime.now(UTC)) if today is None else today
    new_generated = parse_iso_date(new_payload["generado"], "new salud.json: generado")
    if new_generated > today_value:
        raise PublicHealthError("new salud.json: generado is in the future")
    if current_payload is not None:
        current_generated = parse_iso_date(
            current_payload["generado"], "current salud.json: generado"
        )
        if current_generated > today_value:
            raise PublicHealthError("current salud.json: generado is in the future")
        if new_generated < current_generated:
            raise PublicHealthError(
                f"new salud.json was generated on {new_generated}, before the current file "
                f"({current_generated})"
            )

    by_type: dict[str, list[dict[str, Any]]] = {"banco": [], "sofipo": []}
    for inst in new_payload["instituciones"]:
        by_type[str(inst["tipo"])].append(inst)
    if len(by_type["banco"]) < MIN_BANKS:
        raise PublicHealthError(
            f"salud has {len(by_type['banco'])} banks; at least {MIN_BANKS} banks are required"
        )
    if len(by_type["sofipo"]) < MIN_SOFIPOS:
        raise PublicHealthError(
            f"salud has {len(by_type['sofipo'])} SOFIPOs; "
            f"at least {MIN_SOFIPOS} SOFIPOs are required"
        )

    if current_payload is not None:
        current_by_type: dict[str, list[dict[str, Any]]] = {"banco": [], "sofipo": []}
        for inst in current_payload["instituciones"]:
            current_by_type[str(inst["tipo"])].append(inst)
        for kind in ("banco", "sofipo"):
            for field, label in (("capital", "capital"), ("morosidad", "delinquency")):
                new_periods = [
                    str(inst[field]["periodo"])
                    for inst in by_type[kind]
                    if isinstance(inst.get(field), dict)
                ]
                old_periods = [
                    str(inst[field]["periodo"])
                    for inst in current_by_type[kind]
                    if isinstance(inst.get(field), dict)
                ]
                if new_periods and old_periods and max(new_periods) < max(old_periods):
                    raise PublicHealthError(
                        f"{kind} newest {label} month {max(new_periods)} is older than "
                        f"current {max(old_periods)}"
                    )

    if current_payload is not None:
        new_ids = {str(inst["id"]) for inst in new_payload["instituciones"]}
        carried = {str(item) for item in new_payload["arrastradas"]}
        top_two = {
            kind: _top_two_capital_periods(new_payload, kind) for kind in ("banco", "sofipo")
        }
        missing_by_type: dict[str, list[str]] = {"banco": [], "sofipo": []}
        for old_inst in current_payload["instituciones"]:
            inst_id = str(old_inst["id"])
            if inst_id in new_ids or inst_id in carried:
                continue
            kind = str(old_inst["tipo"])
            periods = _capital_periods(old_inst, current_payload["historia"].get(inst_id, {}))
            legitimately_dropped = bool(periods) and not (periods & top_two[kind])
            if not legitimately_dropped:
                missing_by_type[kind].append(inst_id)
        if len(missing_by_type["banco"]) > MAX_MISSING_BANKS:
            raise PublicHealthError(
                f"{len(missing_by_type['banco'])} banks are missing without being carried "
                f"or legitimately dropped (limit {MAX_MISSING_BANKS}): "
                + ", ".join(sorted(missing_by_type["banco"]))
            )
        if len(missing_by_type["sofipo"]) > MAX_MISSING_SOFIPOS:
            raise PublicHealthError(
                f"{len(missing_by_type['sofipo'])} SOFIPOs are missing without being carried "
                f"or legitimately dropped (limit {MAX_MISSING_SOFIPOS}): "
                + ", ".join(sorted(missing_by_type["sofipo"]))
            )

    if not accept_revisions:
        _check_disputed_banks(new_payload)

    carried_ids = {str(item) for item in new_payload["arrastradas"]}
    for kind, limit in (("banco", MAX_MISSING_BANKS), ("sofipo", MAX_MISSING_SOFIPOS)):
        carried_kind = sorted(
            str(inst["id"]) for inst in by_type[kind] if str(inst["id"]) in carried_ids
        )
        if len(carried_kind) > limit:
            raise PublicHealthError(
                f"{len(carried_kind)} institutions of kind {kind} are missing in the new files "
                f"(limit {limit}): " + ", ".join(carried_kind)
            )

    banks = _institution_map(new_payload)
    for code in sorted(REQUIRED_BANKS):
        if code in carried_ids:
            raise PublicHealthError(f"required bank {code} is missing in the new files")
        inst = banks.get(code)
        if inst is None or inst.get("tipo") != "banco":
            raise PublicHealthError(f"required bank {code} is missing")
        capital = inst.get("capital")
        if not isinstance(capital, dict) or capital.get("valor") is None:
            raise PublicHealthError(f"required bank {code} lacks capital value")
        morosidad = inst.get("morosidad")
        if not isinstance(morosidad, dict) or morosidad.get("valor") is None:
            raise PublicHealthError(f"required bank {code} lacks delinquency value")

    for inst in new_payload["instituciones"]:
        inst_id = str(inst["id"])
        kind = str(inst["tipo"])
        if kind == "banco":
            value = _field_decimal(inst, "capital")
            if value is not None and not (ICAP_MIN <= value <= ICAP_MAX):
                raise PublicHealthError(
                    f"{inst_id}: ICAP value {value} is outside {ICAP_MIN}..{ICAP_MAX}"
                )
            for entry in new_payload["historia"][inst_id]["capital"]:
                if entry.get("valor") is None:
                    continue
                value = to_decimal(entry["valor"], allow_none=False)
                assert value is not None
                if not (ICAP_MIN <= value <= ICAP_MAX):
                    raise PublicHealthError(
                        f"{inst_id}: capital history value {value} is outside "
                        f"{ICAP_MIN}..{ICAP_MAX}"
                    )
        value = _field_decimal(inst, "morosidad")
        if value is not None and not (IMOR_MIN <= value <= IMOR_MAX):
            raise PublicHealthError(
                f"{inst_id}: IMOR value {value} is outside {IMOR_MIN}..{IMOR_MAX}"
            )
        for entry in new_payload["historia"][inst_id]["morosidad"]:
            if entry.get("valor") is None:
                continue
            value = to_decimal(entry["valor"], allow_none=False)
            assert value is not None
            if not (IMOR_MIN <= value <= IMOR_MAX):
                raise PublicHealthError(
                    f"{inst_id}: delinquency history value {value} is outside "
                    f"{IMOR_MIN}..{IMOR_MAX}"
                )

    if current_payload is not None:
        new_values = _extract_values(new_payload)
        current_values = _extract_values(current_payload)
        kinds = {str(inst["id"]): str(inst["tipo"]) for inst in current_payload["instituciones"]}
        groups: dict[tuple[str, str], list[tuple[str, str, str]]] = defaultdict(list)
        for key in current_values:
            groups[(kinds[key[0]], key[1])].append(key)
        for kind in ("banco", "sofipo"):
            for field in INSTITUTION_DATUM_FIELDS:
                _check_lost_values(kind, field, new_payload, current_payload)
        for (kind, field), keys in sorted(groups.items()):
            _check_group_changes(
                f"{kind} {field}", keys, current_values, new_values, accept_revisions
            )

    icap_series = _bank_series(new_payload, "capital")
    imor_series = _bank_series(new_payload, "morosidad")
    icap_is_new = True
    imor_is_new = True
    if current_payload is not None:
        new_icap_latest = _latest_series_period(icap_series)
        old_icap_latest = _latest_series_period(_bank_series(current_payload, "capital"))
        new_imor_latest = _latest_series_period(imor_series)
        old_imor_latest = _latest_series_period(_bank_series(current_payload, "morosidad"))
        icap_is_new = new_icap_latest is not None and (
            old_icap_latest is None or new_icap_latest > old_icap_latest
        )
        imor_is_new = new_imor_latest is not None and (
            old_imor_latest is None or new_imor_latest > old_imor_latest
        )
    if icap_is_new:
        median_icap = _median_absolute_change(icap_series)
        if median_icap is not None and median_icap > MEDIAN_ICAP_CHANGE_LIMIT:
            raise PublicHealthError(
                f"median absolute change of bank ICAP in the new month is "
                f"{median_icap} points (limit {MEDIAN_ICAP_CHANGE_LIMIT})"
            )
    if imor_is_new:
        median_imor = _median_absolute_change(imor_series)
        if median_imor is not None and median_imor > MEDIAN_IMOR_CHANGE_LIMIT:
            raise PublicHealthError(
                f"median absolute change of bank IMOR in the new month is "
                f"{median_imor} points (limit {MEDIAN_IMOR_CHANGE_LIMIT})"
            )


def check_health_file(
    new_path: Path,
    current_path: Path | None,
    *,
    accept_revisions: bool = False,
    today: date | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    raw_new = read_json_file(new_path, label="new salud.json", enforce_size=True)
    new_payload = validate_health_payload(raw_new, label="new salud.json")
    current_payload: dict[str, Any] | None = None
    if current_path is not None:
        raw_current = read_json_file(current_path, label="current salud.json", enforce_size=True)
        current_payload = validate_health_payload(raw_current, label="current salud.json")
    check_health_payload(
        new_payload,
        current_payload,
        accept_revisions=accept_revisions,
        today=today,
    )
    changes = (
        compute_change_records(new_payload, current_payload) if current_payload is not None else []
    )
    return new_payload, changes


__all__ = [
    "MAX_PUBLIC_FILE_BYTES",
    "PublicHealthError",
    "build_payload",
    "check_health_file",
    "check_health_payload",
    "compute_change_records",
    "merge_with_current",
    "validate_health_payload",
]
