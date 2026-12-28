"""Export and check the public JSON files served from the ``datos`` branch."""

from __future__ import annotations

import contextlib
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


def _reject_constant(value: str) -> object:
    raise PublicDataError(f"JSON contains a non-finite number: {value}")


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise PublicDataError(f"JSON contains a duplicate key: {key!r}")
        result[key] = value
    return result


def _parse_json_bytes(raw: bytes, *, label: str) -> object:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise PublicDataError(f"{label}: file is not valid UTF-8") from None
    try:
        return json.loads(
            text,
            object_pairs_hook=_unique_object,
            parse_constant=_reject_constant,
        )
    except PublicDataError:
        raise
    except (json.JSONDecodeError, RecursionError):
        raise PublicDataError(f"{label}: file is not valid JSON") from None


def _read_json_file(path: Path, *, label: str, enforce_size: bool) -> object:
    if path.is_symlink():
        raise PublicDataError(f"{label}: refusing symlinked file {path}")
    try:
        raw = path.read_bytes()
    except OSError:
        raise PublicDataError(f"{label}: could not read {path}") from None
    if enforce_size and len(raw) >= MAX_PUBLIC_FILE_BYTES:
        raise PublicDataError(
            f"{label}: file is {len(raw)} bytes; it must be under 1 MB "
            f"({MAX_PUBLIC_FILE_BYTES} bytes)"
        )
    return _parse_json_bytes(raw, label=label)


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
parse_json_bytes = _parse_json_bytes
read_json_file = _read_json_file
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
    new_payload = _read_json_file(new_path, label="new tasas.json", enforce_size=True)
    new_document = validate_rates_payload(
        new_payload,
        require_cita=False,
        official_domains=official_domains,
        label="new tasas.json",
    )
    _check_rates_dates_not_future(new_document, today, label="new tasas.json")
    if current_path is not None:
        current_payload = _read_json_file(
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
    new_payload = _read_json_file(new_path, label="new banxico.json", enforce_size=True)
    new_document = validate_banxico_payload(new_payload, label="new banxico.json")
    if new_document.leido_en > today:
        raise PublicDataError(
            f"new banxico.json leido_en {new_document.leido_en.isoformat()} is in the future"
        )
    if current_path is not None:
        current_payload = _read_json_file(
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


def write_payload_atomic(path: Path, payload: object) -> None:
    """Serialize payload and replace path atomically; write nothing on failure."""
    text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    data = text.encode("utf-8")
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
