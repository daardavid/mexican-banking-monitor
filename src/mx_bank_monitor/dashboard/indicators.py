"""Public official indicators client and pure helpers for the Streamlit dashboard."""

from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, localcontext
from typing import Annotated, Literal

import httpx
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from mx_bank_monitor.dashboard.data import (
    DEFAULT_PAGE_SIZE,
    MAX_LOAD_ATTEMPTS,
    REQUEST_TIMEOUT_SECONDS,
    DashboardDataError,
    ExactDecimal,
    NonEmptyStr,
    StrictDate,
    _ContentRange,
    _iter_month_ends,
    _parse_content_range,
    _reject_json_constant,
    require_publishable_key,
    validate_supabase_url,
)

PUBLIC_INDICATORS_TABLE = "official_indicators_v1"
PUBLIC_INDICATOR_COLUMNS: tuple[str, ...] = (
    "indicator_code",
    "subject_code",
    "subject_label",
    "period_end",
    "indicator_value",
    "unit_code",
    "verification_status",
    "status_reason",
    "category",
    "sources",
    "loaded_at",
)

BANK_CAPITAL_INDICATOR_CODES: tuple[str, ...] = ("bank_icap", "bank_ccb", "bank_ccf")
SOFIPO_INDICATOR_CODES: tuple[str, ...] = (
    "sofipo_nicap",
    "sofipo_total_assets",
    "sofipo_traditional_deposits",
    "sofipo_net_income_ytd",
)
BANXICO_INDICATOR_CODES: tuple[str, ...] = ("cetes_28d", "annual_inflation", "udi")
TOTAL_SYSTEM_SUBJECT_CODE = "banca_multiple_total"
TOTAL_SYSTEM_SUBJECT_LABEL = "Total del sistema"

NO_OFFICIAL_ROWS_TEXT = "Todavía no hay datos publicados de esta sección."
CNBV_SOURCE_CAPTION = "Fuente: CNBV. No es una publicación oficial de la CNBV."
BANXICO_SOURCE_CAPTION = (
    "Fuente: Banco de México (SIE). La inflación anual la calculamos con el INPC."
)

_NO_VALUE_STATUSES = frozenset({"not_available", "not_verified"})

VerificationStatus = Literal[
    "verified_two_files",
    "single_file",
    "verified",
    "reported",
    "calculated",
    "not_available",
    "not_verified",
]
UnitCode = Literal["percent", "MXN", "MXN_per_UDI", "index"]

_DISPLAY_PRECISION = 60
_INDICATOR_CODE_RE = re.compile(r"^[A-Za-z0-9_]+$")
_SPACE_RE = re.compile(r"\s+")
_SUPERSCRIPTS = "\u2070\u00b9\u00b2\u00b3\u2074\u2075\u2076\u2077\u2078\u2079"
_FOOTNOTE_TAIL_RE = re.compile(
    r"(?:\s*(?:\*+"
    r"|(?:[0-9]+|[" + _SUPERSCRIPTS + r"]+)\s*/\s*[0-9]*"
    r"|/[0-9]+"
    r"|[" + _SUPERSCRIPTS + r"]+))+\s*$"
)
_ANTES_PART_RE = re.compile(r"\(\s*antes\b\s*:?\s*([^)]*)\)", re.IGNORECASE)
_ANTES_REMOVAL_RE = re.compile(r"\(\s*antes\b[^)]*\)", re.IGNORECASE)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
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


class OfficialIndicatorSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    file_name: NonEmptyStr
    sha256: NonEmptyStr | None = None
    locator: NonEmptyStr


class OfficialIndicator(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    indicator_code: NonEmptyStr
    subject_code: NonEmptyStr
    subject_label: NonEmptyStr
    period_end: StrictDate
    indicator_value: ExactDecimal | None
    unit_code: UnitCode
    verification_status: VerificationStatus
    status_reason: NonEmptyStr | None = None
    category: NonEmptyStr | None = None
    sources: Annotated[tuple[OfficialIndicatorSource, ...], Field(min_length=1)]
    loaded_at: AwareDatetime

    @model_validator(mode="after")
    def _value_matches_status(self) -> OfficialIndicator:
        is_missing = self.verification_status in _NO_VALUE_STATUSES
        if (self.indicator_value is None) != is_missing:
            raise ValueError(
                "indicator_value must be null exactly when verification_status is "
                "not_available or not_verified"
            )
        return self


@dataclass(frozen=True, slots=True)
class IndicatorPoint:
    period_end: date
    value: Decimal | None
    indicator: OfficialIndicator | None


class _MissingTable:
    pass


_MISSING_TABLE = _MissingTable()


def _normalize_indicator_codes(indicator_codes: Iterable[str]) -> tuple[str, ...]:
    if isinstance(indicator_codes, str):
        raise DashboardDataError("Indicator codes must be a collection of codes.")
    codes: list[str] = []
    seen: set[str] = set()
    for code in indicator_codes:
        if not isinstance(code, str) or not _INDICATOR_CODE_RE.fullmatch(code):
            raise DashboardDataError("Indicator code is missing or malformed.")
        if code not in seen:
            seen.add(code)
            codes.append(code)
    if not codes:
        raise DashboardDataError("At least one indicator code is required.")
    return tuple(codes)


def _is_missing_table_body(body: str) -> bool:
    try:
        payload = json.loads(body)
    except (ValueError, TypeError):
        return False
    return isinstance(payload, dict) and payload.get("code") == "PGRST205"


def _fetch_indicator_page(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    indicator_codes: tuple[str, ...],
    *,
    limit: int,
    offset: int,
) -> tuple[list[OfficialIndicator], _ContentRange] | _MissingTable | None:
    params = {
        "select": ",".join(PUBLIC_INDICATOR_COLUMNS),
        "order": "indicator_code,subject_code,period_end",
        "indicator_code": f"in.({','.join(indicator_codes)})",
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
        raise DashboardDataError(
            "Network error while loading published official indicators."
        ) from None

    if response.status_code == 404:
        if offset == 0 and _is_missing_table_body(response.text):
            return _MISSING_TABLE
        raise DashboardDataError(
            "Published official indicators request failed with HTTP 404."
        )
    if response.status_code == 416 and offset > 0:
        return None
    if 300 <= response.status_code < 400:
        raise DashboardDataError(
            "Unexpected redirect while loading published official indicators."
        )
    if response.status_code not in (200, 206):
        raise DashboardDataError(
            "Published official indicators request failed with "
            f"HTTP {response.status_code}."
        )

    content_range = _parse_content_range(response.headers.get("content-range"))
    try:
        payload = json.loads(
            response.text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except (ValueError, TypeError):
        raise DashboardDataError(
            "Published official indicators response contained invalid JSON."
        ) from None

    if not isinstance(payload, list):
        raise DashboardDataError(
            "Published official indicators response must be a JSON array."
        )

    rows: list[OfficialIndicator] = []
    for item in payload:
        if not isinstance(item, dict):
            raise DashboardDataError(
                "Published official indicators response contained a malformed row."
            )
        try:
            rows.append(OfficialIndicator.model_validate(item))
        except (ValidationError, ValueError, TypeError):
            raise DashboardDataError(
                "Published official indicators row failed validation."
            ) from None
    return rows, content_range


def _load_indicator_snapshot_once(
    client: httpx.Client,
    endpoint: str,
    publishable_key: str,
    indicator_codes: tuple[str, ...],
    *,
    page_size: int,
) -> tuple[tuple[OfficialIndicator, ...], int] | _MissingTable | None:
    collected: list[OfficialIndicator] = []
    seen_keys: set[tuple[str, str, date]] = set()
    expected_total: int | None = None
    offset = 0
    pages = 0

    while True:
        page = _fetch_indicator_page(
            client,
            endpoint,
            publishable_key,
            indicator_codes,
            limit=page_size,
            offset=offset,
        )
        if isinstance(page, _MissingTable):
            return _MISSING_TABLE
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
                raise DashboardDataError(
                    "Published official indicators range disagreed with row count."
                )
            if expected_total == 0 and offset == 0:
                return (), pages
            raise DashboardDataError(
                "Published official indicators paging ended before reaching total."
            )

        assert content_range.end is not None
        expected_page_len = content_range.end - content_range.start + 1
        if content_range.start != offset or len(page_rows) != expected_page_len:
            raise DashboardDataError(
                "Published official indicators range disagreed with returned rows."
            )

        for row in page_rows:
            key = (row.indicator_code, row.subject_code, row.period_end)
            if key in seen_keys:
                return None
            seen_keys.add(key)
            collected.append(row)

        if len(collected) > expected_total:
            raise DashboardDataError(
                "Published official indicators returned more rows than Content-Range."
            )
        if len(collected) == expected_total:
            return tuple(collected), pages

        offset += len(page_rows)


def load_official_indicators(
    client: httpx.Client,
    base_url: str,
    publishable_key: str,
    *,
    indicator_codes: Iterable[str],
    page_size: int = DEFAULT_PAGE_SIZE,
) -> tuple[OfficialIndicator, ...]:
    """Load the chosen indicators from public.official_indicators_v1 through Supabase REST."""
    if type(page_size) is not int or page_size < 1:
        raise DashboardDataError("Page size must be a positive integer.")
    codes = _normalize_indicator_codes(indicator_codes)
    validated_url = validate_supabase_url(base_url)
    validated_key = require_publishable_key(publishable_key)
    endpoint = f"{validated_url}/rest/v1/{PUBLIC_INDICATORS_TABLE}"

    previous: tuple[OfficialIndicator, ...] | None = None
    for _ in range(MAX_LOAD_ATTEMPTS):
        snapshot = _load_indicator_snapshot_once(
            client,
            endpoint,
            validated_key,
            codes,
            page_size=page_size,
        )
        if isinstance(snapshot, _MissingTable):
            return ()
        if snapshot is None:
            previous = None
            continue
        rows, pages = snapshot
        if pages == 1 or rows == previous:
            return rows
        previous = rows

    raise DashboardDataError(
        "Published official indicators changed repeatedly during loading."
    )


def _clean_subject_label(label: str) -> str:
    cleaned = _SPACE_RE.sub(" ", label).strip()
    cleaned = _FOOTNOTE_TAIL_RE.sub("", cleaned).strip()
    return _SPACE_RE.sub(" ", cleaned).strip()


def has_footnote_mark(label: str) -> bool:
    """Return True when the raw label ends with a CNBV footnote mark."""
    return _FOOTNOTE_TAIL_RE.search(label) is not None


def _plain_name_part(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return _NON_ALNUM_RE.sub("", plain)


def _name_core(label: str) -> str:
    without_antes = _ANTES_REMOVAL_RE.sub("", _clean_subject_label(label))
    return _plain_name_part(without_antes)


def _antes_parts(label: str) -> tuple[str, ...]:
    cleaned = _clean_subject_label(label)
    return tuple(
        part
        for match in _ANTES_PART_RE.finditer(cleaned)
        if (part := _plain_name_part(match.group(1)))
    )


def _same_subject_name(left: str, right: str) -> bool:
    left_core = _name_core(left)
    right_core = _name_core(right)
    if left_core and right_core and (
        left_core in right_core or right_core in left_core
    ):
        return True
    if left_core and any(
        left_core in part or part in left_core for part in _antes_parts(right)
    ):
        return True
    if right_core and any(
        right_core in part or part in right_core for part in _antes_parts(left)
    ):
        return True
    return bool(left_core and right_core and left_core == right_core)


def _newest_clean_labels(rows: Sequence[OfficialIndicator]) -> dict[str, str]:
    newest: dict[str, OfficialIndicator] = {}
    for row in rows:
        prior = newest.get(row.subject_code)
        if prior is None or row.period_end > prior.period_end:
            newest[row.subject_code] = row
    return {
        code: (
            TOTAL_SYSTEM_SUBJECT_LABEL
            if code == TOTAL_SYSTEM_SUBJECT_CODE
            else _clean_subject_label(row.subject_label)
        )
        for code, row in newest.items()
    }


def display_subject_labels(rows: Sequence[OfficialIndicator]) -> dict[str, str]:
    """Return one cleaned label per subject, using the label of its newest period."""
    cleaned = _newest_clean_labels(rows)
    counts: dict[str, int] = {}
    for label in cleaned.values():
        counts[label] = counts.get(label, 0) + 1
    return {
        code: f"{label} ({code})" if counts[label] > 1 else label
        for code, label in cleaned.items()
    }


def month_subject_labels(
    rows: Sequence[OfficialIndicator],
    month: date,
) -> dict[str, str]:
    """Return each subject's cleaned label for one month, noting real renames."""
    newest = _newest_clean_labels(rows)
    labels: dict[str, str] = {}
    for row in rows:
        if row.period_end != month or row.subject_code in labels:
            continue
        code = row.subject_code
        if code == TOTAL_SYSTEM_SUBJECT_CODE:
            labels[code] = TOTAL_SYSTEM_SUBJECT_LABEL
            continue
        current = _clean_subject_label(row.subject_label)
        latest = newest.get(code, current)
        if _same_subject_name(current, latest):
            labels[code] = current
        else:
            labels[code] = f"{current} (hoy {latest})"
    return labels


def former_names(
    rows: Sequence[OfficialIndicator],
    subject_code: str,
) -> tuple[str, ...]:
    """Return earlier really different cleaned names of one subject in time order."""
    if subject_code == TOTAL_SYSTEM_SUBJECT_CODE:
        return ()
    scoped = [row for row in rows if row.subject_code == subject_code]
    if not scoped:
        return ()
    newest = _newest_clean_labels(scoped)[subject_code]
    names: list[str] = []
    for row in sorted(scoped, key=lambda item: (item.period_end, item.indicator_code)):
        label = _clean_subject_label(row.subject_label)
        if _same_subject_name(label, newest):
            continue
        if any(_same_subject_name(label, prior) for prior in names):
            continue
        names.append(label)
    return tuple(names)


def sofipo_status_text(row: OfficialIndicator) -> str:
    """Describe a SOFIPO NICAP row using its status, reason, value, and raw label."""
    if row.verification_status == "not_verified":
        state = "La CNBV publicó un número, pero no pudimos comprobarlo"
    else:
        reason = row.status_reason or ""
        if "nicap=n.c." in reason:
            state = "La CNBV dice que no se puede calcular"
        elif "n.a." in reason:
            state = "La CNBV dice que no aplica"
        elif "n.d." in reason:
            state = "La CNBV dice que no está disponible"
        elif "requirement=0" in reason:
            state = "Sin requerimiento de capital; no se calcula"
        elif row.indicator_value is not None:
            if row.indicator_value >= Decimal("131"):
                state = "En categoría 1"
            elif row.indicator_value >= Decimal("100"):
                state = "Abajo de 131%"
            else:
                state = "Abajo de 100%"
        else:
            state = "Sin número en el archivo de la CNBV"
    if has_footnote_mark(row.subject_label):
        state = f"{state}; la CNBV agrega una nota"
    return state


def available_months(rows: Sequence[OfficialIndicator]) -> tuple[date, ...]:
    return tuple(sorted({row.period_end for row in rows}, reverse=True))


def latest_month(rows: Sequence[OfficialIndicator]) -> date | None:
    return max((row.period_end for row in rows), default=None)


def rows_for_month(
    rows: Sequence[OfficialIndicator],
    period_end: date,
) -> tuple[OfficialIndicator, ...]:
    matched = [row for row in rows if row.period_end == period_end]
    matched.sort(
        key=lambda row: (
            row.subject_label.casefold(),
            row.subject_code,
            row.indicator_code,
        )
    )
    return tuple(matched)


def subject_series(
    rows: Sequence[OfficialIndicator],
    subject_code: str,
    *,
    indicator_code: str | None = None,
) -> tuple[IndicatorPoint, ...]:
    """Build a monthly series with None gaps from the subject's first to the latest month."""
    scoped = [
        row
        for row in rows
        if indicator_code is None or row.indicator_code == indicator_code
    ]
    metric_latest = latest_month(scoped)
    if metric_latest is None:
        return ()
    by_year_month: dict[tuple[int, int], OfficialIndicator] = {}
    for row in scoped:
        if row.subject_code != subject_code:
            continue
        key = (row.period_end.year, row.period_end.month)
        prior = by_year_month.get(key)
        if prior is None or row.period_end > prior.period_end:
            by_year_month[key] = row
    if not by_year_month:
        return ()
    first_date = min(row.period_end for row in by_year_month.values())
    points: list[IndicatorPoint] = []
    for month_end in _iter_month_ends(first_date, metric_latest):
        found = by_year_month.get((month_end.year, month_end.month))
        if found is None:
            points.append(IndicatorPoint(period_end=month_end, value=None, indicator=None))
        else:
            points.append(
                IndicatorPoint(
                    period_end=found.period_end,
                    value=found.indicator_value,
                    indicator=found,
                )
            )
    return tuple(points)


def _quantize_half_up(value: Decimal, places: int) -> Decimal:
    with localcontext() as context:
        context.prec = _DISPLAY_PRECISION
        quantizer = Decimal(1).scaleb(-places)
        rounded = value.quantize(quantizer, rounding=ROUND_HALF_UP)
        if rounded == 0:
            return Decimal(0).quantize(quantizer)
        return rounded


def format_percent(value: Decimal, *, places: int = 2) -> str:
    rounded = _quantize_half_up(value, places)
    return f"{rounded:,.{places}f}%"


def format_udi(value: Decimal) -> str:
    rounded = _quantize_half_up(value, 6)
    return f"{rounded:,.6f} pesos"


def format_mxn_millions(value: Decimal) -> str:
    with localcontext() as context:
        context.prec = _DISPLAY_PRECISION
        millions = value / Decimal("1000000")
    rounded = _quantize_half_up(millions, 2)
    return f"{rounded:,.2f} millones de pesos"


def plotly_value(value: Decimal) -> float:
    """Floats are used only when handing coordinates to Plotly."""
    return float(value)


def plotly_millions(value: Decimal) -> float:
    """Floats are used only when handing millions coordinates to Plotly."""
    with localcontext() as context:
        context.prec = _DISPLAY_PRECISION
        millions = value / Decimal("1000000")
    return float(millions)


def format_date_es(value: date) -> str:
    return f"{value.day} de {_SPANISH_MONTHS[value.month - 1]} de {value.year}"
