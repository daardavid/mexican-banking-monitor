"""Export and check the public JSON files served from the ``datos`` branch."""

from __future__ import annotations

import calendar
import contextlib
import csv
import io
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Final, cast
from urllib.parse import urlsplit

from mx_bank_monitor.ingestion.banxico_sie import parse_sie_response

BANXICO_FUENTE: Final = "Banco de México"
_SIE_BASE: Final = (
    "https://www.banxico.org.mx/SieInternet/"
    "consultarDirectorioInternetAction.do?sector=8&accion=consultarCuadro&idCuadro="
)
BANXICO_URLS: Final[dict[str, str]] = {
    "udi": f"{_SIE_BASE}CP150&locale=es",
    "cetes": f"{_SIE_BASE}CF107&locale=es",
    "inflacion": f"{_SIE_BASE}CP146&locale=es",
}
BANXICO_SERIES_IDS: Final[dict[str, str]] = {
    "udi": "SP68257",
    "cetes": "SF43936",
    "inflacion": "SP1",
}
BANXICO_SERIES_ORDER: Final = ("udi", "cetes", "inflacion")
UDI_LOOKBACK_DAYS: Final = 60
HISTORY_START: Final = date(2022, 1, 1)
MAX_PUBLIC_FILE_BYTES: Final = 1_000_000
MAX_RATE: Final = Decimal("20")
MAX_GAT: Final = Decimal("25")
MAX_VALID_DAYS: Final = 10

RATE_KEYS_WITH_CITA: Final = (
    "id",
    "institucion",
    "tipo",
    "producto",
    "tasa_anual_pct",
    "tipo_tasa",
    "plazo_dias",
    "condiciones",
    "monto_minimo_mxn",
    "monto_maximo_mxn",
    "gat_nominal_pct",
    "url",
    "leida_el",
    "vence_el",
    "cita",
)
RATE_KEYS: Final = tuple(key for key in RATE_KEYS_WITH_CITA if key != "cita")
LINK_KEYS: Final = ("institucion", "producto", "url", "motivo")
RATES_TOP_KEYS: Final = ("generado", "tasas", "solo_enlace")

_DATE_RE: Final = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_SIGNED_DECIMAL_RE: Final = re.compile(r"^-?[0-9]+(?:\.[0-9]+)?$")
_UNSIGNED_DECIMAL_RE: Final = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_INFLATION_RE: Final = re.compile(r"^-?[0-9]+\.[0-9]{2}$")
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_PRINTABLE_URL_FORBIDDEN: Final = re.compile(r"[\s\x00-\x1f\x7f]")


class PublicDataError(ValueError):
    """A public data file failed export or publication validation."""


@dataclass(frozen=True, slots=True)
class RatesDocument:
    generado: date
    leida_dates: tuple[date, ...]


@dataclass(frozen=True, slots=True)
class BanxicoPoint:
    day: date
    value: str
    decimal: Decimal


@dataclass(frozen=True, slots=True)
class BanxicoSeries:
    key: str
    series_id: str
    title: str
    url: str
    points: tuple[BanxicoPoint, ...]

    @property
    def last_day(self) -> date:
        return self.points[-1].day


@dataclass(frozen=True, slots=True)
class BanxicoDocument:
    leido_en: date
    sha256: str
    udi: BanxicoSeries
    cetes: BanxicoSeries
    inflacion: BanxicoSeries


def reject_json_constant(value: str) -> object:
    raise PublicDataError(f"JSON contains a non-finite number: {value}")


def unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PublicDataError(f"JSON contains a duplicate key: {key!r}")
        result[key] = value
    return result


def parse_json_bytes(raw: bytes, *, label: str) -> object:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PublicDataError(f"{label}: file is not valid UTF-8") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=unique_json_object,
            parse_constant=reject_json_constant,
        )
    except PublicDataError:
        raise
    except (json.JSONDecodeError, RecursionError):
        raise PublicDataError(f"{label}: file is not valid JSON") from None


def read_file_bytes(
    path: Path,
    *,
    label: str,
    max_bytes: int | None = None,
) -> bytes:
    """Read a regular input file, rejecting symbolic links and oversized files."""
    if path.is_symlink():
        raise PublicDataError(f"{label}: input must not be a symlink: {path}")
    try:
        raw = path.read_bytes()
    except OSError:
        raise PublicDataError(f"{label}: could not read {path}") from None
    if max_bytes is not None and len(raw) >= max_bytes:
        if max_bytes == MAX_PUBLIC_FILE_BYTES:
            raise PublicDataError(
                f"{label}: file is {len(raw)} bytes; it must be under 1 MB "
                f"({MAX_PUBLIC_FILE_BYTES} bytes)"
            )
        raise PublicDataError(
            f"{label}: file is {len(raw)} bytes; it must be under {max_bytes} bytes"
        )
    return raw


def read_json_file(path: Path, *, label: str, enforce_size: bool) -> object:
    raw = read_file_bytes(
        path,
        label=label,
        max_bytes=MAX_PUBLIC_FILE_BYTES if enforce_size else None,
    )
    return parse_json_bytes(raw, label=label)


def _mapping(value: object, label: str) -> dict[str, object]:
    if not isinstance(value, dict) or any(type(key) is not str for key in value):
        raise PublicDataError(f"{label} must be an object")
    return cast(dict[str, object], value)


def _list(value: object, label: str) -> list[object]:
    if not isinstance(value, list):
        raise PublicDataError(f"{label} must be a list")
    return value


def _exact_keys(
    value: dict[str, object],
    expected: tuple[str, ...],
    label: str,
) -> None:
    keys = set(value)
    wanted = set(expected)
    if keys != wanted:
        missing = sorted(wanted - keys)
        extra = sorted(keys - wanted)
        details: list[str] = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if extra:
            details.append("unexpected " + ", ".join(extra))
        raise PublicDataError(f"{label}: invalid keys ({'; '.join(details)})")


def _text(
    mapping: dict[str, object],
    key: str,
    label: str,
    *,
    allow_null: bool = False,
    max_length: int | None = None,
) -> str | None:
    value = mapping[key]
    if value is None and allow_null:
        return None
    if not isinstance(value, str) or not value.strip():
        raise PublicDataError(f"{label}: {key} must be non-empty text")
    if max_length is not None and len(value) > max_length:
        raise PublicDataError(
            f"{label}: {key} is too long ({len(value)} > {max_length} characters)"
        )
    return value


def _parse_iso_date(raw: object, label: str) -> date:
    if not isinstance(raw, str) or _DATE_RE.fullmatch(raw) is None:
        raise PublicDataError(f"{label}: invalid ISO date {raw!r}")
    try:
        return date.fromisoformat(raw)
    except ValueError:
        raise PublicDataError(f"{label}: invalid ISO date {raw!r}") from None


def _decimal(
    mapping: dict[str, object],
    key: str,
    label: str,
    *,
    pattern: re.Pattern[str],
    allow_null: bool = False,
) -> Decimal | None:
    value = mapping[key]
    if value is None and allow_null:
        return None
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise PublicDataError(f"{label}: {key} must be an exact decimal string")
    try:
        number = Decimal(value)
    except ArithmeticError:
        raise PublicDataError(f"{label}: {key} must be an exact decimal string") from None
    if not number.is_finite():
        raise PublicDataError(f"{label}: {key} must be finite")
    return number


# Public names of the strict JSON helpers shared with other public export modules.
mapping = _mapping
list_value = _list
exact_keys = _exact_keys
text = _text
parse_iso_date = _parse_iso_date
decimal = _decimal


def _plazo_dias(mapping: dict[str, object], label: str) -> int | None:
    value = mapping["plazo_dias"]
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PublicDataError(f"{label}: plazo_dias must be a positive integer or null")
    return value


def _https_url(mapping: dict[str, object], key: str, label: str) -> str:
    value = mapping[key]
    if not isinstance(value, str) or not value:
        raise PublicDataError(f"{label}: {key} must be an https URL")
    if _PRINTABLE_URL_FORBIDDEN.search(value) is not None:
        raise PublicDataError(f"{label}: {key} must be an https URL without spaces")
    parts = urlsplit(value)
    if (
        parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise PublicDataError(f"{label}: {key} must be an absolute https URL")
    return value


def _http_url(mapping: dict[str, object], key: str, label: str) -> str:
    value = mapping[key]
    if not isinstance(value, str) or not value:
        raise PublicDataError(f"{label}: {key} must be an http or https URL")
    if _PRINTABLE_URL_FORBIDDEN.search(value) is not None:
        raise PublicDataError(f"{label}: {key} must be an http or https URL without spaces")
    try:
        parts = urlsplit(value)
    except ValueError:
        raise PublicDataError(f"{label}: {key} must be an absolute http or https URL") from None
    if (
        parts.scheme not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
    ):
        raise PublicDataError(
            f"{label}: {key} must be an absolute http or https URL without credentials"
        )
    return value


def _official_domain(
    url: str,
    institution: str,
    official_domains: dict[str, tuple[str, ...]],
    label: str,
) -> None:
    domains = official_domains.get(institution)
    if domains is None:
        raise PublicDataError(f"{label}: institution {institution!r} is not configured")
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    normalized = tuple(domain.strip().lower().rstrip(".") for domain in domains)
    if not any(host == domain or host.endswith("." + domain) for domain in normalized):
        raise PublicDataError(
            f"{label}: url {url!r} is outside the official domains of {institution!r}"
        )


def validate_rates_payload(
    payload: object,
    *,
    require_cita: bool,
    official_domains: dict[str, tuple[str, ...]] | None,
    label: str,
) -> RatesDocument:
    """Validate the strict public tasas contract and return its reading dates."""
    root = _mapping(payload, label)
    _exact_keys(root, RATES_TOP_KEYS, label)
    generado = _parse_iso_date(root["generado"], f"{label}: generado")
    raw_tasas = _list(root["tasas"], f"{label}: tasas")
    raw_links = _list(root["solo_enlace"], f"{label}: solo_enlace")
    expected_rate_keys = RATE_KEYS_WITH_CITA if require_cita else RATE_KEYS

    seen_ids: set[str] = set()
    leida_dates: list[date] = []
    for index, raw in enumerate(raw_tasas, start=1):
        where = f"{label}: tasas[{index}]"
        rate = _mapping(raw, where)
        _exact_keys(rate, expected_rate_keys, where)
        rate_id = _text(rate, "id", where)
        assert rate_id is not None
        if rate_id in seen_ids:
            raise PublicDataError(f"{where}: duplicate id {rate_id!r}")
        seen_ids.add(rate_id)
        institucion = _text(rate, "institucion", where)
        assert institucion is not None
        tipo = _text(rate, "tipo", where)
        if tipo not in {"banco", "sofipo"}:
            raise PublicDataError(f"{where}: unknown tipo {tipo!r}")
        _text(rate, "producto", where)
        rate_value = _decimal(
            rate,
            "tasa_anual_pct",
            where,
            pattern=_SIGNED_DECIMAL_RE,
        )
        assert rate_value is not None
        if not (Decimal("0") < rate_value <= MAX_RATE):
            raise PublicDataError(f"{where}: tasa_anual_pct must satisfy 0 < rate <= 20")
        tipo_tasa = _text(rate, "tipo_tasa", where)
        if tipo_tasa not in {"fija", "variable", "promocional", "no_dice"}:
            raise PublicDataError(f"{where}: unknown tipo_tasa {tipo_tasa!r}")
        _plazo_dias(rate, where)
        _text(rate, "condiciones", where)
        minimo = _decimal(
            rate,
            "monto_minimo_mxn",
            where,
            pattern=_UNSIGNED_DECIMAL_RE,
            allow_null=True,
        )
        maximo = _decimal(
            rate,
            "monto_maximo_mxn",
            where,
            pattern=_UNSIGNED_DECIMAL_RE,
            allow_null=True,
        )
        if minimo is not None and maximo is not None and minimo > maximo:
            raise PublicDataError(f"{where}: monto_minimo_mxn exceeds monto_maximo_mxn")
        gat = _decimal(
            rate,
            "gat_nominal_pct",
            where,
            pattern=_SIGNED_DECIMAL_RE,
            allow_null=True,
        )
        if gat is not None and not (Decimal("0") <= gat <= MAX_GAT):
            raise PublicDataError(f"{where}: gat_nominal_pct must be between 0 and 25")
        url = _https_url(rate, "url", where)
        if official_domains is not None:
            _official_domain(url, institucion, official_domains, where)
        leida = _parse_iso_date(rate["leida_el"], f"{where}: leida_el")
        vence = _parse_iso_date(rate["vence_el"], f"{where}: vence_el")
        if vence < leida:
            raise PublicDataError(f"{where}: vence_el is before leida_el")
        if leida > generado:
            raise PublicDataError(f"{where}: leida_el is after generado")
        if vence > leida + timedelta(days=MAX_VALID_DAYS):
            raise PublicDataError(
                f"{where}: vence_el must be at most {MAX_VALID_DAYS} days after leida_el"
            )
        if require_cita:
            _text(rate, "cita", where)
        leida_dates.append(leida)

    for index, raw in enumerate(raw_links, start=1):
        where = f"{label}: solo_enlace[{index}]"
        link = _mapping(raw, where)
        _exact_keys(link, LINK_KEYS, where)
        institucion = _text(link, "institucion", where)
        assert institucion is not None
        _text(link, "producto", where, allow_null=True)
        url = _https_url(link, "url", where)
        if official_domains is not None:
            _official_domain(url, institucion, official_domains, where)
        _text(link, "motivo", where)

    return RatesDocument(generado=generado, leida_dates=tuple(leida_dates))


def _check_rates_dates_not_future(
    document: RatesDocument,
    today: date,
    *,
    label: str,
) -> None:
    if document.generado > today:
        raise PublicDataError(
            f"{label}: generado {document.generado.isoformat()} is in the future"
        )
    for leida in document.leida_dates:
        if leida > today:
            raise PublicDataError(f"{label}: leida_el {leida.isoformat()} is in the future")


def build_public_rates_payload(
    rates_payload: object,
    *,
    today: date,
    label: str = "rates",
) -> dict[str, object]:
    """Validate rates.json and return the exact public tasas.json without cita."""
    document = validate_rates_payload(
        rates_payload,
        require_cita=True,
        official_domains=None,
        label=label,
    )
    _check_rates_dates_not_future(document, today, label=label)
    root = _mapping(rates_payload, label)
    tasas = _list(root["tasas"], f"{label}: tasas")
    links = _list(root["solo_enlace"], f"{label}: solo_enlace")
    public_tasas: list[dict[str, object]] = []
    for raw in tasas:
        rate = _mapping(raw, f"{label}: tasa")
        public_tasas.append({key: rate[key] for key in RATE_KEYS})
    public_links: list[dict[str, object]] = []
    for raw in links:
        link = _mapping(raw, f"{label}: link")
        public_links.append({key: link[key] for key in LINK_KEYS})
    return {
        "generado": root["generado"],
        "tasas": public_tasas,
        "solo_enlace": public_links,
    }


def validate_banxico_payload(payload: object, *, label: str) -> BanxicoDocument:
    """Validate the strict public banxico.json contract."""
    root = _mapping(payload, label)
    _exact_keys(root, ("fuente", "leido_en", "sha256", "series"), label)
    if root["fuente"] != BANXICO_FUENTE:
        raise PublicDataError(f"{label}: fuente must be {BANXICO_FUENTE!r}")
    leido_en = _parse_iso_date(root["leido_en"], f"{label}: leido_en")
    sha256 = root["sha256"]
    if not isinstance(sha256, str) or _SHA256_RE.fullmatch(sha256) is None:
        raise PublicDataError(f"{label}: sha256 must be 64 lowercase hexadecimal digits")
    raw_series = _mapping(root["series"], f"{label}: series")
    _exact_keys(raw_series, BANXICO_SERIES_ORDER, f"{label}: series")

    parsed_series: dict[str, BanxicoSeries] = {}
    for key in BANXICO_SERIES_ORDER:
        where = f"{label}: series.{key}"
        raw = _mapping(raw_series[key], where)
        _exact_keys(raw, ("id", "titulo", "url", "datos"), where)
        if raw["id"] != BANXICO_SERIES_IDS[key]:
            raise PublicDataError(f"{where}: id must be {BANXICO_SERIES_IDS[key]!r}")
        title = raw["titulo"]
        if not isinstance(title, str) or not title.strip():
            raise PublicDataError(f"{where}: titulo must be non-empty text")
        if raw["url"] != BANXICO_URLS[key]:
            raise PublicDataError(f"{where}: url must be {BANXICO_URLS[key]!r}")
        raw_datos = _list(raw["datos"], f"{where}: datos")
        if not raw_datos:
            raise PublicDataError(f"{where}: datos must not be empty")
        points: list[BanxicoPoint] = []
        previous: date | None = None
        for index, raw_point in enumerate(raw_datos, start=1):
            point_where = f"{where}.datos[{index}]"
            point = _mapping(raw_point, point_where)
            _exact_keys(point, ("fecha", "valor"), point_where)
            day = _parse_iso_date(point["fecha"], f"{point_where}: fecha")
            if key == "inflacion" and day.day != 1:
                raise PublicDataError(f"{point_where}: inflation dates must be the first of month")
            if previous is not None and day <= previous:
                raise PublicDataError(f"{where}: dates must be strictly increasing")
            previous = day
            raw_value = point["valor"]
            if key == "inflacion":
                if not isinstance(raw_value, str) or _INFLATION_RE.fullmatch(raw_value) is None:
                    raise PublicDataError(
                        f"{point_where}: inflation valor must have exactly two decimals"
                    )
                value = Decimal(raw_value)
                if not value.is_finite():
                    raise PublicDataError(f"{point_where}: valor must be finite")
            else:
                if (
                    not isinstance(raw_value, str)
                    or _UNSIGNED_DECIMAL_RE.fullmatch(raw_value) is None
                ):
                    raise PublicDataError(f"{point_where}: valor must be a positive decimal")
                value = Decimal(raw_value)
                if not value.is_finite() or value <= 0:
                    raise PublicDataError(f"{point_where}: valor must be a positive decimal")
            points.append(BanxicoPoint(day=day, value=raw_value, decimal=value))
        parsed_series[key] = BanxicoSeries(
            key=key,
            series_id=raw["id"] if isinstance(raw["id"], str) else "",
            title=title,
            url=raw["url"] if isinstance(raw["url"], str) else "",
            points=tuple(points),
        )

    udi = parsed_series["udi"]
    if not any(point.day <= leido_en for point in udi.points):
        raise PublicDataError(f"{label}: UDI series has no value on or before leido_en")
    if (leido_en - udi.last_day).days > 60:
        raise PublicDataError(
            f"{label}: UDI last value is more than 60 days before leido_en"
        )
    return BanxicoDocument(
        leido_en=leido_en,
        sha256=sha256,
        udi=udi,
        cetes=parsed_series["cetes"],
        inflacion=parsed_series["inflacion"],
    )


def _decimal_text(value: Decimal) -> str:
    return format(value, "f")


def _inflation_text(current: Decimal, previous: Decimal) -> str:
    if previous == 0:
        raise PublicDataError("INPC base value must not be zero")
    hundredths = round((Fraction(current) / Fraction(previous) - 1) * 10000)
    rounded = (Decimal(hundredths) / Decimal(100)).quantize(Decimal("0.01"))
    return format(rounded, "f")


def build_banxico_payload(
    response_bytes: bytes,
    *,
    read_on: date,
    source_file: str = "",
) -> dict[str, object]:
    """Strictly parse one saved Banxico response and build public banxico.json."""
    if type(read_on) is not date:
        raise TypeError("read_on must be a date")
    parsed = parse_sie_response(response_bytes, source_file=source_file)
    udi_series = parsed.by_code("udi")
    cetes_series = parsed.by_code("cetes_28")
    inpc_series = parsed.by_code("inpc")

    udi_values = sorted(
        (item.date, item.value)
        for item in udi_series.observations
        if item.value is not None
    )
    if not udi_values:
        raise PublicDataError("UDI series has no published values")
    start = read_on - timedelta(days=UDI_LOOKBACK_DAYS)
    last_udi = max(day for day, _ in udi_values)
    udi_rows = [
        (day, _decimal_text(value))
        for day, value in udi_values
        if start <= day <= last_udi and value is not None
    ]
    if not udi_rows:
        raise PublicDataError(
            "UDI series has no values from 60 days before the read date "
            "to the last published day"
        )

    cetes_rows = [
        (item.date, _decimal_text(item.value))
        for item in cetes_series.observations
        if item.value is not None and item.date >= HISTORY_START
    ]
    if not cetes_rows:
        raise PublicDataError("CETES series has no values since January 2022")

    inpc_by_month: dict[date, Decimal] = {
        item.date: item.value
        for item in inpc_series.observations
        if item.value is not None
    }
    inflation_rows: list[tuple[date, str]] = []
    for day in sorted(inpc_by_month):
        if day < HISTORY_START:
            continue
        previous_day = date(day.year - 1, day.month, day.day)
        previous = inpc_by_month.get(previous_day)
        if previous is None:
            continue
        current = inpc_by_month[day]
        assert current is not None
        inflation_rows.append((day, _inflation_text(current, previous)))
    if not inflation_rows:
        raise PublicDataError("INPC series yields no annual inflation since January 2022")

    def datos(rows: list[tuple[date, str]]) -> list[dict[str, str]]:
        return [
            {"fecha": day.isoformat(), "valor": value}
            for day, value in rows
        ]

    payload: dict[str, object] = {
        "fuente": BANXICO_FUENTE,
        "leido_en": read_on.isoformat(),
        "sha256": parsed.source_sha256,
        "series": {
            "udi": {
                "id": udi_series.series_id,
                "titulo": udi_series.title.strip(),
                "url": BANXICO_URLS["udi"],
                "datos": datos(udi_rows),
            },
            "cetes": {
                "id": cetes_series.series_id,
                "titulo": cetes_series.title.strip(),
                "url": BANXICO_URLS["cetes"],
                "datos": datos(cetes_rows),
            },
            "inflacion": {
                "id": inpc_series.series_id,
                "titulo": inpc_series.title.strip(),
                "url": BANXICO_URLS["inflacion"],
                "datos": datos(inflation_rows),
            },
        },
    }
    validate_banxico_payload(payload, label="exported banxico")
    return payload


def check_tasas_file(
    new_path: Path,
    current_path: Path | None,
    *,
    official_domains: dict[str, tuple[str, ...]],
    today: date,
) -> RatesDocument:
    new_payload = read_json_file(new_path, label="new tasas.json", enforce_size=True)
    new_document = validate_rates_payload(
        new_payload,
        require_cita=False,
        official_domains=official_domains,
        label="new tasas.json",
    )
    _check_rates_dates_not_future(new_document, today, label="new tasas.json")
    if current_path is not None:
        current_payload = read_json_file(
            current_path,
            label="current tasas.json",
            enforce_size=True,
        )
        current_document = validate_rates_payload(
            current_payload,
            require_cita=False,
            # An institution removed or renamed later must not block every new file.
            official_domains=None,
            label="current tasas.json",
        )
        _check_rates_dates_not_future(
            current_document,
            today,
            label="current tasas.json",
        )
        if new_document.generado < current_document.generado:
            raise PublicDataError(
                f"new tasas.json read date {new_document.generado.isoformat()} "
                f"is older than current read date {current_document.generado.isoformat()}"
            )
    return new_document


def _overlap_must_match(
    name: str,
    new_series: BanxicoSeries,
    current_series: BanxicoSeries,
) -> None:
    current = {point.day: point.decimal for point in current_series.points}
    for point in new_series.points:
        old_value = current.get(point.day)
        if old_value is not None and old_value != point.decimal:
            raise PublicDataError(
                f"{name} value changed for past date {point.day.isoformat()}: "
                f"current {old_value} != new {point.decimal}; review is required"
            )


def check_banxico_file(
    new_path: Path,
    current_path: Path | None,
    *,
    today: date,
    accept_revisions: bool = False,
) -> BanxicoDocument:
    new_payload = read_json_file(new_path, label="new banxico.json", enforce_size=True)
    new_document = validate_banxico_payload(new_payload, label="new banxico.json")
    if new_document.leido_en > today:
        raise PublicDataError(
            f"new banxico.json leido_en {new_document.leido_en.isoformat()} is in the future"
        )
    if current_path is not None:
        current_payload = read_json_file(
            current_path,
            label="current banxico.json",
            enforce_size=True,
        )
        current_document = validate_banxico_payload(
            current_payload,
            label="current banxico.json",
        )
        if current_document.leido_en > today:
            raise PublicDataError(
                "current banxico.json leido_en "
                f"{current_document.leido_en.isoformat()} is in the future"
            )
        if new_document.leido_en < current_document.leido_en:
            raise PublicDataError(
                f"new banxico.json read date {new_document.leido_en.isoformat()} "
                f"is older than current read date {current_document.leido_en.isoformat()}"
            )
        for name in BANXICO_SERIES_ORDER:
            new_series = cast(BanxicoSeries, getattr(new_document, name))
            current_series = cast(BanxicoSeries, getattr(current_document, name))
            if new_series.last_day < current_series.last_day:
                raise PublicDataError(
                    f"{name} last date {new_series.last_day.isoformat()} is earlier than "
                    f"current last date {current_series.last_day.isoformat()}"
                )
        if not accept_revisions:
            _overlap_must_match("UDI", new_document.udi, current_document.udi)
            _overlap_must_match("CETES", new_document.cetes, current_document.cetes)
            _overlap_must_match("inflation", new_document.inflacion, current_document.inflacion)

    udi = new_document.udi
    if udi.last_day < today:
        raise PublicDataError(
            f"UDI last date {udi.last_day.isoformat()} does not cover today "
            f"{today.isoformat()} in Mexico City"
        )
    for previous, current in zip(udi.points, udi.points[1:], strict=False):
        if abs(current.decimal - previous.decimal) * Decimal(100) >= abs(previous.decimal):
            raise PublicDataError(
                f"UDI changed by 1% or more from {previous.day.isoformat()} "
                f"to {current.day.isoformat()}"
            )
    return new_document


CARDS_SOURCE: Final = "Banco de México"
CARDS_SOURCE_URL: Final = "https://www.banxico.org.mx/tarjetascat/"
CARDS_GROUPS: Final[tuple[tuple[str, str], ...]] = (
    ("classic_up_to_4500", "Clásica, límite hasta $4,500"),
    ("classic_4501_to_8000", "Clásica, de $4,501 a $8,000"),
    ("classic_8001_to_15000", "Clásica, de $8,001 a $15,000"),
    ("classic_over_15000", "Clásica, más de $15,000"),
    ("gold", "Oro"),
    ("platinum", "Platino"),
)
CARD_GROUP_IDS: Final = tuple(group_id for group_id, _ in CARDS_GROUPS)
CARD_GROUP_ORDER: Final[dict[str, int]] = {
    group_id: index for index, group_id in enumerate(CARD_GROUP_IDS)
}
CARDS_TOP_KEYS: Final = ("source", "url", "data_month", "generado", "groups", "cards")
CARDS_GROUP_KEYS: Final = ("id", "label")
CARDS_CARD_KEYS: Final = ("group", "name", "fee", "cat", "url")
CARDS_CHANGE_KEYS: Final = (
    "detectado",
    "data_month",
    "group",
    "name",
    "campo",
    "antes",
    "ahora",
)
CARDS_CHANGE_FIELDS: Final = ("fee", "cat", "url")
# The June 2026 edition prints 1,540.8% for one secured card without a fee.
MAX_CARD_CAT: Final = Decimal("5000")
MAX_CARD_FEE: Final = 50000
# A data month older than this many calendar months is stale.
MAX_CARD_AGE_MONTHS: Final = 24
# A newer file must keep at least this share of the current cards in each group.
MIN_GROUP_CARD_RATIO: Final = Decimal("0.60")
# A newer file must keep at least this share of the current cards in total.
MIN_TOTAL_CARD_RATIO: Final = Decimal("0.75")
# For the same data month, at most this share of shared cards may change CAT or fee.
MAX_SAME_MONTH_CHANGE_RATIO: Final = Decimal("0.30")
# For a newer data month, shared cards may move by this many CAT points at the median.
MAX_NEWER_MONTH_MEDIAN_CAT_CHANGE: Final = Decimal("15")
# For a newer data month, at least this share of current cards must remain by name.
MIN_NEWER_MONTH_RETAINED_RATIO: Final = Decimal("0.50")
# The change history keeps the newest entries only.
MAX_CARD_CHANGES: Final = 500

_CARD_FEE_RE: Final = re.compile(r"^(?:0|[1-9]\d*)$")
_CARD_CAT_RE: Final = re.compile(r"^(?:0|[1-9]\d*)(?:\.\d)?$")
_CARDS_CSV_DATE_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_CARDS_CSV_POSITION_RE: Final = re.compile(r"^[1-9]\d*$")
_CARDS_CSV_URL_RE: Final = re.compile(r"^(?:https?://|www\.)[^\s]+$", re.IGNORECASE)
_CARDS_CSV_REQUIRED: Final = (
    "data_month",
    "card_group",
    "position",
    "card_name",
    "information_url",
    "annual_fee_mxn",
    "advertised_cat_percent",
)


@dataclass(frozen=True, slots=True)
class PublicCard:
    group: str
    name: str
    fee: str
    cat: str
    url: str
    fee_value: int
    cat_value: Decimal


@dataclass(frozen=True, slots=True)
class CardsDocument:
    generado: date
    data_month: date
    cards: tuple[PublicCard, ...]

    def counts(self) -> dict[str, int]:
        result = {group_id: 0 for group_id in CARD_GROUP_IDS}
        for card in self.cards:
            result[card.group] += 1
        return result


def validate_cards_payload(payload: object, *, label: str) -> CardsDocument:
    """Validate the strict public tarjetas.json contract."""
    root = _mapping(payload, label)
    _exact_keys(root, CARDS_TOP_KEYS, label)
    if root["source"] != CARDS_SOURCE:
        raise PublicDataError(f"{label}: source must be {CARDS_SOURCE!r}")
    if root["url"] != CARDS_SOURCE_URL:
        raise PublicDataError(f"{label}: url must be {CARDS_SOURCE_URL!r}")
    data_month = _parse_iso_date(root["data_month"], f"{label}: data_month")
    generado = _parse_iso_date(root["generado"], f"{label}: generado")
    raw_groups = _list(root["groups"], f"{label}: groups")
    if len(raw_groups) != len(CARDS_GROUPS):
        raise PublicDataError(f"{label}: groups must list the six card groups in order")
    for index, (raw_group, (group_id, group_label)) in enumerate(
        zip(raw_groups, CARDS_GROUPS, strict=True),
        start=1,
    ):
        where = f"{label}: groups[{index}]"
        group = _mapping(raw_group, where)
        _exact_keys(group, CARDS_GROUP_KEYS, where)
        if group["id"] != group_id or group["label"] != group_label:
            raise PublicDataError(f"{where}: expected id {group_id!r} and label {group_label!r}")

    raw_cards = _list(root["cards"], f"{label}: cards")
    if not raw_cards:
        raise PublicDataError(f"{label}: cards must contain at least one card")
    cards: list[PublicCard] = []
    seen: set[tuple[str, str]] = set()
    counts = {group_id: 0 for group_id in CARD_GROUP_IDS}
    previous_position = -1
    for index, raw_card in enumerate(raw_cards, start=1):
        where = f"{label}: cards[{index}]"
        card = _mapping(raw_card, where)
        _exact_keys(card, CARDS_CARD_KEYS, where)
        group_name = _text(card, "group", where)
        assert group_name is not None
        if group_name not in CARD_GROUP_ORDER:
            raise PublicDataError(f"{where}: unknown group {group_name!r}")
        position = CARD_GROUP_ORDER[group_name]
        if position < previous_position:
            raise PublicDataError(
                f"{where}: cards must be ordered and contiguous by canonical group order"
            )
        previous_position = position
        name = _text(card, "name", where)
        assert name is not None
        fee = _text(card, "fee", where)
        assert fee is not None
        if _CARD_FEE_RE.fullmatch(fee) is None:
            raise PublicDataError(f"{where}: fee must be a whole-peso string")
        fee_value = int(fee)
        if fee_value > MAX_CARD_FEE:
            raise PublicDataError(f"{where}: fee must be between 0 and {MAX_CARD_FEE}")
        cat = _text(card, "cat", where)
        assert cat is not None
        if _CARD_CAT_RE.fullmatch(cat) is None:
            raise PublicDataError(f"{where}: CAT must be a decimal string with at most one decimal")
        cat_value = Decimal(cat)
        if not cat_value.is_finite() or not (Decimal("0") < cat_value <= MAX_CARD_CAT):
            raise PublicDataError(f"{where}: CAT must be greater than 0 and at most 5000")
        url = _http_url(card, "url", where)
        key = (group_name, name)
        if key in seen:
            raise PublicDataError(
                f"{where}: repeated card for group {group_name!r} and name {name!r}"
            )
        seen.add(key)
        counts[group_name] += 1
        cards.append(
            PublicCard(
                group=group_name,
                name=name,
                fee=fee,
                cat=cat,
                url=url,
                fee_value=fee_value,
                cat_value=cat_value,
            )
        )
    missing = [group_id for group_id in CARD_GROUP_IDS if counts[group_id] == 0]
    if missing:
        raise PublicDataError(
            f"{label}: every card group must have at least one card; missing {', '.join(missing)}"
        )
    return CardsDocument(
        generado=generado,
        data_month=data_month,
        cards=tuple(cards),
    )


@dataclass(frozen=True, slots=True)
class _CardsCsvRow:
    line: int
    data_month: str
    group: str
    position: int
    name: str
    url: str
    fee: str
    cat: str


def _clean_required(
    row: dict[str | None, str | list[str] | None],
    column: str,
    line: int,
) -> str:
    value = row.get(column)
    if value is None:
        raise PublicDataError(f"línea {line}: falta la columna {column}")
    text = str(value).strip()
    if not text:
        raise PublicDataError(f"línea {line}: {column} está vacío")
    return text


def _parse_cards_data_month(text: str, line: int) -> str:
    text = text.strip()
    if _CARDS_CSV_DATE_RE.match(text) is None:
        raise PublicDataError(f"línea {line}: data_month inválido: {text!r}")
    try:
        date.fromisoformat(text)
    except ValueError as exc:
        raise PublicDataError(f"línea {line}: data_month inválido: {text!r}") from exc
    return text


def _parse_cards_group(text: str, line: int) -> str:
    if text not in CARD_GROUP_ORDER:
        raise PublicDataError(f"línea {line}: grupo desconocido: {text!r}")
    return text


def _parse_cards_position(text: str, line: int) -> int:
    if _CARDS_CSV_POSITION_RE.match(text) is None:
        raise PublicDataError(f"línea {line}: posición inválida: {text!r}")
    return int(text)


def _parse_cards_fee(text: str, line: int) -> str:
    try:
        value = Decimal(text)
    except ArithmeticError as exc:
        raise PublicDataError(f"línea {line}: anualidad inválida: {text!r}") from exc
    if not value.is_finite():
        raise PublicDataError(f"línea {line}: anualidad inválida: {text!r}")
    if value < 0:
        raise PublicDataError(f"línea {line}: la anualidad no puede ser negativa: {text!r}")
    if value != value.to_integral_value():
        raise PublicDataError(f"línea {line}: la anualidad debe ser un peso entero: {text!r}")
    return str(int(value))


def _format_card_decimal(value: Decimal) -> str:
    text = format(value.normalize(), "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _parse_cards_cat(text: str, line: int) -> str:
    try:
        value = Decimal(text)
    except ArithmeticError as exc:
        raise PublicDataError(f"línea {line}: CAT inválido: {text!r}") from exc
    if not value.is_finite() or value <= 0:
        raise PublicDataError(f"línea {line}: el CAT debe ser mayor que cero: {text!r}")
    return _format_card_decimal(value)


def _parse_cards_url(text: str, line: int) -> str:
    raw = text.strip()
    if not raw or _CARDS_CSV_URL_RE.match(raw) is None:
        raise PublicDataError(f"línea {line}: URL inválida (se requiere http(s) o www.): {text!r}")
    if raw.lower().startswith("www."):
        raw = "https://" + raw
    if _CARDS_CSV_URL_RE.match(raw) is None:
        raise PublicDataError(f"línea {line}: URL inválida: {text!r}")
    return raw


def load_cards_csv_rows(path: Path) -> list[_CardsCsvRow]:
    """Read and validate the CSV produced by read-banxico-cards."""
    raw = read_file_bytes(path, label="cards CSV", max_bytes=MAX_PUBLIC_FILE_BYTES)
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise PublicDataError("cards CSV: file is not valid UTF-8") from None
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if reader.fieldnames is None:
        raise PublicDataError("el CSV está vacío o no tiene encabezados")
    missing = [column for column in _CARDS_CSV_REQUIRED if column not in reader.fieldnames]
    if missing:
        raise PublicDataError(f"faltan columnas en el CSV: {', '.join(missing)}")
    rows: list[_CardsCsvRow] = []
    for row in reader:
        line = reader.line_num
        if None in row:
            raise PublicDataError(f"línea {line}: sobran columnas")
        if not any((value or "").strip() for value in row.values() if isinstance(value, str)):
            continue
        rows.append(
            _CardsCsvRow(
                line=line,
                data_month=_parse_cards_data_month(_clean_required(row, "data_month", line), line),
                group=_parse_cards_group(_clean_required(row, "card_group", line), line),
                position=_parse_cards_position(_clean_required(row, "position", line), line),
                name=_clean_required(row, "card_name", line),
                url=_parse_cards_url(_clean_required(row, "information_url", line), line),
                fee=_parse_cards_fee(_clean_required(row, "annual_fee_mxn", line), line),
                cat=_parse_cards_cat(_clean_required(row, "advertised_cat_percent", line), line),
            )
        )
    if not rows:
        raise PublicDataError("el CSV no tiene filas de tarjetas")
    return rows


def _validate_export_cards_payload(payload: dict[str, object]) -> None:
    if payload.get("source") != CARDS_SOURCE:
        raise PublicDataError("source inválido")
    if payload.get("url") != CARDS_SOURCE_URL:
        raise PublicDataError("url inválida")
    data_month = payload.get("data_month")
    if not isinstance(data_month, str) or _CARDS_CSV_DATE_RE.match(data_month) is None:
        raise PublicDataError("data_month inválido")
    try:
        date.fromisoformat(data_month)
    except ValueError as exc:
        raise PublicDataError("data_month inválido") from exc
    generado = payload.get("generado")
    if not isinstance(generado, str) or _CARDS_CSV_DATE_RE.match(generado) is None:
        raise PublicDataError("generado inválido")
    try:
        date.fromisoformat(generado)
    except ValueError as exc:
        raise PublicDataError("generado inválido") from exc
    groups = payload.get("groups")
    if groups != [{"id": group_id, "label": label} for group_id, label in CARDS_GROUPS]:
        raise PublicDataError("groups inválido")
    cards = payload.get("cards")
    if not isinstance(cards, list) or not cards:
        raise PublicDataError("cards debe ser una lista con al menos una tarjeta")
    counts = {group_id: 0 for group_id in CARD_GROUP_IDS}
    for index, raw_card in enumerate(cards, start=1):
        if not isinstance(raw_card, dict):
            raise PublicDataError(f"tarjeta {index}: inválida")
        card = cast(dict[str, object], raw_card)
        if card.get("group") not in CARD_GROUP_ORDER:
            raise PublicDataError(f"tarjeta {index}: grupo desconocido")
        name = card.get("name")
        if not isinstance(name, str) or not name.strip():
            raise PublicDataError(f"tarjeta {index}: nombre inválido")
        fee = card.get("fee")
        if not isinstance(fee, str) or re.match(r"^\d+$", fee) is None:
            raise PublicDataError(f"tarjeta {index}: anualidad inválida")
        cat = card.get("cat")
        if not isinstance(cat, str) or not cat:
            raise PublicDataError(f"tarjeta {index}: CAT inválido")
        try:
            cat_value = Decimal(cat)
        except ArithmeticError as exc:
            raise PublicDataError(f"tarjeta {index}: CAT inválido") from exc
        if not cat_value.is_finite() or cat_value <= 0:
            raise PublicDataError(f"tarjeta {index}: CAT inválido")
        url = card.get("url")
        if not isinstance(url, str) or _CARDS_CSV_URL_RE.match(url) is None:
            raise PublicDataError(f"tarjeta {index}: URL inválida")
        if url.lower().startswith("www."):
            raise PublicDataError(f"tarjeta {index}: la URL debe empezar con http(s)://")
        group_value = cast(str, card["group"])
        counts[group_value] += 1
    for group_id, count in counts.items():
        if count == 0:
            continue
        group_cards = [card for card in cards if card.get("group") == group_id]
        start = cards.index(group_cards[0])
        if cards[start : start + count] != group_cards:
            raise PublicDataError(f"el grupo {group_id} no es contiguo")


def build_public_cards_payload(
    cards_path: Path,
    *,
    generado: date,
) -> dict[str, object]:
    """Build the public tarjetas.json payload from a read-banxico-cards CSV."""
    rows = load_cards_csv_rows(cards_path)
    months = {row.data_month for row in rows}
    if len(months) != 1:
        raise PublicDataError(
            f"data_month debe ser el mismo en todas las filas: {sorted(months)!r}"
        )
    data_month = months.pop()
    by_group: dict[str, list[_CardsCsvRow]] = {}
    for row in rows:
        by_group.setdefault(row.group, []).append(row)
    for group_id, group_rows in by_group.items():
        positions = [row.position for row in group_rows]
        expected = list(range(1, len(group_rows) + 1))
        if len(set(positions)) != len(positions) or sorted(positions) != expected:
            raise PublicDataError(
                f"el grupo {group_id} debe tener posiciones 1..{len(group_rows)} "
                "sin huecos ni repetidas"
            )
    cards: list[dict[str, object]] = []
    for group_id in CARD_GROUP_IDS:
        group_rows = sorted(by_group.get(group_id, []), key=lambda row: row.position)
        for row in group_rows:
            cards.append(
                {
                    "group": group_id,
                    "name": row.name,
                    "fee": row.fee,
                    "cat": row.cat,
                    "url": row.url,
                }
            )
    payload: dict[str, object] = {
        "source": CARDS_SOURCE,
        "url": CARDS_SOURCE_URL,
        "data_month": data_month,
        "generado": generado.isoformat(),
        "groups": [{"id": group_id, "label": label} for group_id, label in CARDS_GROUPS],
        "cards": cards,
    }
    _validate_export_cards_payload(payload)
    return payload


def _subtract_months(day: date, months: int) -> date:
    total = day.year * 12 + day.month - 1 - months
    year, month_index = divmod(total, 12)
    month = month_index + 1
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, min(day.day, last_day))


def _median(values: list[Decimal]) -> Decimal:
    ordered = sorted(values)
    midpoint = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[midpoint]
    return (ordered[midpoint - 1] + ordered[midpoint]) / Decimal(2)


def check_cards_file(
    new_path: Path,
    current_path: Path | None,
    *,
    today: date,
    accept_revisions: bool = False,
) -> CardsDocument:
    new_payload = read_json_file(new_path, label="new tarjetas.json", enforce_size=True)
    new_document = validate_cards_payload(new_payload, label="new tarjetas.json")
    if new_document.data_month > today:
        raise PublicDataError(
            f"new tarjetas.json data_month {new_document.data_month.isoformat()} "
            f"is in the future (today in Mexico City is {today.isoformat()})"
        )
    oldest = _subtract_months(today, MAX_CARD_AGE_MONTHS)
    if new_document.data_month < oldest:
        raise PublicDataError(
            f"new tarjetas.json data_month {new_document.data_month.isoformat()} "
            f"is older than {MAX_CARD_AGE_MONTHS} months "
            f"(oldest accepted is {oldest.isoformat()})"
        )
    if current_path is None:
        return new_document
    current_payload = read_json_file(
        current_path,
        label="current tarjetas.json",
        enforce_size=True,
    )
    current_document = validate_cards_payload(current_payload, label="current tarjetas.json")
    if current_document.data_month > today:
        raise PublicDataError(
            f"current tarjetas.json data_month {current_document.data_month.isoformat()} "
            f"is in the future (today in Mexico City is {today.isoformat()})"
        )
    if new_document.data_month < current_document.data_month:
        raise PublicDataError(
            f"new tarjetas.json data_month {new_document.data_month.isoformat()} "
            f"is older than current data_month {current_document.data_month.isoformat()}"
        )
    if new_document.generado < current_document.generado:
        raise PublicDataError(
            f"new tarjetas.json was generated on {new_document.generado.isoformat()}, "
            f"before the current file ({current_document.generado.isoformat()})"
        )
    if accept_revisions:
        # A person checked the new edition: only the comparison limits below are skipped.
        return new_document
    new_counts = new_document.counts()
    current_counts = current_document.counts()
    for group_id in CARD_GROUP_IDS:
        new_count = new_counts[group_id]
        current_count = current_counts[group_id]
        if Decimal(new_count) < Decimal(current_count) * MIN_GROUP_CARD_RATIO:
            raise PublicDataError(
                f"new tarjetas.json group {group_id} has {new_count} cards; "
                f"must be at least {int(MIN_GROUP_CARD_RATIO * Decimal(100))}% "
                f"of the current {current_count}"
            )
    if (
        Decimal(len(new_document.cards))
        < Decimal(len(current_document.cards)) * MIN_TOTAL_CARD_RATIO
    ):
        raise PublicDataError(
            f"new tarjetas.json has {len(new_document.cards)} cards; must be at least "
            f"{int(MIN_TOTAL_CARD_RATIO * Decimal(100))}% of the current "
            f"{len(current_document.cards)}"
        )
    current_by_key = {(card.group, card.name): card for card in current_document.cards}
    new_by_key = {(card.group, card.name): card for card in new_document.cards}
    shared_keys = [key for key in new_by_key if key in current_by_key]
    if new_document.data_month == current_document.data_month:
        changed = sum(
            1
            for key in shared_keys
            if new_by_key[key].fee_value != current_by_key[key].fee_value
            or new_by_key[key].cat_value != current_by_key[key].cat_value
        )
        if Decimal(changed) > Decimal(len(shared_keys)) * MAX_SAME_MONTH_CHANGE_RATIO:
            raise PublicDataError(
                f"new tarjetas.json changed CAT or fee for {changed} of "
                f"{len(shared_keys)} shared cards; at most "
                f"{int(MAX_SAME_MONTH_CHANGE_RATIO * Decimal(100))}% may change for the same "
                "data_month"
            )
    else:
        if (
            Decimal(len(shared_keys))
            < Decimal(len(current_document.cards)) * MIN_NEWER_MONTH_RETAINED_RATIO
        ):
            raise PublicDataError(
                f"new tarjetas.json keeps {len(shared_keys)} of "
                f"{len(current_document.cards)} current cards; at least "
                f"{int(MIN_NEWER_MONTH_RETAINED_RATIO * Decimal(100))}% must remain present "
                "by (group, name)"
            )
        if shared_keys:
            median_change = _median(
                [
                    abs(new_by_key[key].cat_value - current_by_key[key].cat_value)
                    for key in shared_keys
                ]
            )
            if median_change > MAX_NEWER_MONTH_MEDIAN_CAT_CHANGE:
                raise PublicDataError(
                    f"new tarjetas.json median absolute CAT change for shared cards is "
                    f"{median_change} points; maximum is "
                    f"{MAX_NEWER_MONTH_MEDIAN_CAT_CHANGE}"
                )
    return new_document


def validate_cards_history(payload: object, *, label: str) -> list[dict[str, str]]:
    """Validate the cambios-tarjetas.json list."""
    raw_entries = _list(payload, label)
    entries: list[dict[str, str]] = []
    for index, raw_entry in enumerate(raw_entries, start=1):
        where = f"{label}[{index}]"
        entry = _mapping(raw_entry, where)
        _exact_keys(entry, CARDS_CHANGE_KEYS, where)
        detectado = _parse_iso_date(entry["detectado"], f"{where}: detectado")
        data_month = _parse_iso_date(entry["data_month"], f"{where}: data_month")
        group_name = _text(entry, "group", where)
        assert group_name is not None
        if group_name not in CARD_GROUP_ORDER:
            raise PublicDataError(f"{where}: unknown group {group_name!r}")
        name = _text(entry, "name", where)
        assert name is not None
        campo = _text(entry, "campo", where)
        if campo not in CARDS_CHANGE_FIELDS:
            raise PublicDataError(f"{where}: unknown campo {campo!r}")
        antes = _text(entry, "antes", where)
        ahora = _text(entry, "ahora", where)
        assert antes is not None and ahora is not None
        entries.append(
            {
                "detectado": detectado.isoformat(),
                "data_month": data_month.isoformat(),
                "group": group_name,
                "name": name,
                "campo": campo,
                "antes": antes,
                "ahora": ahora,
            }
        )
    return entries


def _read_cards_history(path: Path) -> list[dict[str, str]]:
    if path.is_symlink():
        raise PublicDataError(f"cambios-tarjetas.json: input must not be a symlink: {path}")
    if not path.exists():
        return []
    payload = read_json_file(path, label="cambios-tarjetas.json", enforce_size=True)
    return validate_cards_history(payload, label="cambios-tarjetas.json")


def cards_equal_ignoring_generado(new_payload: object, current_payload: object) -> bool:
    new_root = dict(_mapping(new_payload, "new tarjetas.json"))
    current_root = dict(_mapping(current_payload, "current tarjetas.json"))
    new_root.pop("generado", None)
    current_root.pop("generado", None)
    return new_root == current_root


def card_changes(
    current_document: CardsDocument,
    new_document: CardsDocument,
    *,
    today: date,
) -> list[dict[str, str]]:
    """Return one change entry per changed value for the same data month."""
    if new_document.data_month != current_document.data_month:
        return []
    current_by_key = {(card.group, card.name): card for card in current_document.cards}
    entries: list[dict[str, str]] = []
    data_month = new_document.data_month.isoformat()
    for card in new_document.cards:
        previous = current_by_key.get((card.group, card.name))
        if previous is None:
            continue
        fields = (
            ("fee", previous.fee_value != card.fee_value, previous.fee, card.fee),
            ("cat", previous.cat_value != card.cat_value, previous.cat, card.cat),
            ("url", previous.url != card.url, previous.url, card.url),
        )
        for campo, changed, before, after in fields:
            if changed:
                entries.append(
                    {
                        "detectado": today.isoformat(),
                        "data_month": data_month,
                        "group": card.group,
                        "name": card.name,
                        "campo": campo,
                        "antes": before,
                        "ahora": after,
                    }
                )
    return entries


def apply_public_cards_update(
    new_path: Path,
    target_path: Path,
    history_path: Path,
    *,
    today: date,
) -> bool:
    """Apply a validated tarjetas update to the work folder; False means no change."""
    new_raw = read_file_bytes(
        new_path,
        label="new tarjetas.json",
        max_bytes=MAX_PUBLIC_FILE_BYTES,
    )
    new_payload = parse_json_bytes(new_raw, label="new tarjetas.json")
    new_document = validate_cards_payload(new_payload, label="new tarjetas.json")
    entries: list[dict[str, str]] = []
    if target_path.exists() or target_path.is_symlink():
        current_raw = read_file_bytes(
            target_path,
            label="current tarjetas.json",
            max_bytes=MAX_PUBLIC_FILE_BYTES,
        )
        current_payload = parse_json_bytes(current_raw, label="current tarjetas.json")
        current_document = validate_cards_payload(
            current_payload,
            label="current tarjetas.json",
        )
        if cards_equal_ignoring_generado(new_payload, current_payload):
            return False
        entries = _read_cards_history(history_path)
        entries.extend(card_changes(current_document, new_document, today=today))
    else:
        entries = _read_cards_history(history_path)
    write_payload_atomic(history_path, entries[-MAX_CARD_CHANGES:])
    write_bytes_atomic(target_path, new_raw)
    return True


def write_bytes_atomic(path: Path, data: bytes) -> None:
    """Write bytes and replace path atomically; write nothing on failure."""
    parent = path.parent
    temp_path: Path | None = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.tmp-", dir=parent)
        temp_path = Path(temp_name)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        temp_path = None
    except OSError:
        raise PublicDataError(f"could not write {path}") from None
    finally:
        if temp_path is not None:
            with contextlib.suppress(OSError):
                temp_path.unlink()


def write_payload_atomic(path: Path, payload: object) -> None:
    """Serialize payload and replace path atomically; write nothing on failure."""
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    write_bytes_atomic(path, text.encode("utf-8"))
