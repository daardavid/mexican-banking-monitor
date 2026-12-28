"""Reader for three official Banco de Mexico (Banxico) SIE series.

The reader validates saved or fetched API responses strictly. It never puts the
API token in a URL, error message, log line, or CSV row.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from typing import Final, NoReturn, cast

import httpx
from pydantic import SecretStr

SIE_ORIGIN: Final = "https://www.banxico.org.mx"
SIE_SERIES_URL: Final = f"{SIE_ORIGIN}/SieAPIRest/service/v1/series"
SIE_TIMEOUT_SECONDS: Final = 30.0
MAX_ATTEMPTS: Final = 3
ANNUAL_INFLATION_CODE: Final = "inpc_annual"
_RETRY_DELAY_SECONDS: Final = (1.0, 2.0)
_TOKEN_PATTERN = re.compile(r"[\x21-\x7e]+")
_DATE_PATTERN = re.compile(r"[0-9]{2}/[0-9]{2}/[0-9]{4}")
_NUMBER_PATTERN = re.compile(r"-?(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?")


@dataclass(frozen=True, slots=True)
class SeriesDefinition:
    """One reviewed series id and its accepted title words."""

    code: str
    series_id: str
    title_alternatives: tuple[tuple[str, ...], ...]
    # Words of the sibling series: another subject, unit or average.
    rejected_phrases: tuple[str, ...] = ()


# The ids were checked on the public SIE site and the titles in a real API response of 2026-12-27.
# An unexpected title rejects the response.
SERIES: Final[tuple[SeriesDefinition, ...]] = (
    SeriesDefinition(
        code="udi",
        series_id="SP68257",
        title_alternatives=(("udi",), ("udis",), ("unidades de inversion",)),
    ),
    SeriesDefinition(
        code="inpc",
        series_id="SP1",
        title_alternatives=(
            ("indice nacional de precios al consumidor",),
            ("inpc",),
            # The API title on 2026-12-27, with the letters of "Indice General" spaced out.
            ("ipc por objeto del gasto nacional", "i n d i c e g e n e r a l"),
        ),
        rejected_phrases=("subyacente", "no subyacente", "variacion", "alimentos", "inflacion"),
    ),
    SeriesDefinition(
        code="cetes_28",
        series_id="SF43936",
        title_alternatives=(
            ("cetes", "28"),
            ("certificados de la tesoreria", "28"),
        ),
        rejected_phrases=("monto", "plazo en dias", "promedio", "mensual", "precio"),
    ),
)
_SERIES_BY_ID: Final[dict[str, SeriesDefinition]] = {
    item.series_id: item for item in SERIES
}


class SieError(Exception):
    """Base error with a secret-safe message."""


class SieParseError(SieError):
    """The Banxico SIE response failed strict validation."""


class SieFetchError(SieError):
    """The Banxico SIE request failed with a safe, body-free message."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class SieObservation:
    """One dated series value. ``None`` is an explicit N/E gap, never zero."""

    date: date
    value: Decimal | None

    @property
    def status(self) -> str:
        return "not_available" if self.value is None else "reported"


@dataclass(frozen=True, slots=True)
class SieSeries:
    code: str
    series_id: str
    title: str
    observations: tuple[SieObservation, ...]


@dataclass(frozen=True, slots=True)
class SieResponse:
    series: tuple[SieSeries, ...]
    source_file: str = ""
    source_sha256: str = ""

    def by_code(self, code: str) -> SieSeries:
        for item in self.series:
            if item.code == code:
                return item
        raise SieParseError(f"missing series {code}")


@dataclass(frozen=True, slots=True)
class AnnualInflation:
    date: date
    value: Decimal


def _reject_json_constant(value: str) -> NoReturn:
    raise SieParseError("the Banxico SIE response contains a non-finite number")


def _require_mapping(value: object, message: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise SieParseError(message)
    if any(type(key) is not str for key in value):
        raise SieParseError(message)
    return cast(dict[str, object], value)


def _require_list(value: object, message: str) -> list[object]:
    if not isinstance(value, list):
        raise SieParseError(message)
    return cast(list[object], value)


def _normalize_title(value: str) -> str:
    decomposed = unicodedata.normalize("NFKD", value)
    without_accents = "".join(
        character for character in decomposed if not unicodedata.combining(character)
    )
    return " ".join(without_accents.casefold().split())


def _contains_words(tokens: list[str], phrase: str) -> bool:
    required = re.findall(r"[a-z0-9]+", phrase)
    if not required:
        return False
    width = len(required)
    return any(
        tokens[index : index + width] == required
        for index in range(len(tokens) - width + 1)
    )


def _title_matches(title: str, definition: SeriesDefinition) -> bool:
    tokens = re.findall(r"[a-z0-9]+", _normalize_title(title))
    if any(_contains_words(tokens, phrase) for phrase in definition.rejected_phrases):
        return False
    return any(
        all(_contains_words(tokens, phrase) for phrase in alternative)
        for alternative in definition.title_alternatives
    )


def _parse_fecha(raw: object, definition: SeriesDefinition) -> date:
    if type(raw) is not str or _DATE_PATTERN.fullmatch(raw) is None:
        raise SieParseError(f"series {definition.series_id} has an invalid date")
    day_text, month_text, year_text = raw.split("/")
    try:
        parsed = date(int(year_text), int(month_text), int(day_text))
    except ValueError:
        raise SieParseError(f"series {definition.series_id} has an invalid date") from None
    if definition.code == "inpc" and parsed.day != 1:
        raise SieParseError("INPC dates must be the first day of a month")
    return parsed


def _parse_value(raw: object, definition: SeriesDefinition) -> Decimal | None:
    if type(raw) is not str:
        raise SieParseError(f"series {definition.series_id} has non-text data")
    text = raw.strip()
    if text == "N/E":
        return None
    if _NUMBER_PATTERN.fullmatch(text) is None:
        raise SieParseError(f"series {definition.series_id} has invalid numeric text")
    return Decimal(text.replace(",", ""))


def _parse_series(
    raw: object,
    seen_ids: set[str],
) -> SieSeries:
    item = _require_mapping(raw, "a Banxico SIE series entry is not an object")
    series_id = item.get("idSerie")
    if type(series_id) is not str:
        raise SieParseError("a Banxico SIE series entry has no string idSerie")
    if series_id in seen_ids:
        raise SieParseError(f"duplicate series {series_id}")
    definition = _SERIES_BY_ID.get(series_id)
    if definition is None:
        raise SieParseError(f"unknown series {series_id}")
    seen_ids.add(series_id)

    if "error" in item:
        raise SieParseError(f"series {series_id} was returned with an error")
    title = item.get("titulo")
    if type(title) is not str:
        raise SieParseError(f"series {series_id} has no string title")
    # The title goes to a CSV file: a spreadsheet must not run it.
    if not title.isprintable() or title[:1] in ("=", "+", "-", "@"):
        raise SieParseError(f"series {series_id} has an unsafe title")
    if not _title_matches(title, definition):
        raise SieParseError(f"series {series_id} title does not match the reviewed definition")

    raw_data = item.get("datos", [])
    data = _require_list(raw_data, f"series {series_id} has an invalid datos field")

    values: dict[date, Decimal | None] = {}
    for entry in data:
        record = _require_mapping(entry, f"series {series_id} has an invalid data entry")
        if "fecha" not in record or "dato" not in record:
            raise SieParseError(f"series {series_id} data entry is missing fecha or dato")
        observed_date = _parse_fecha(record["fecha"], definition)
        observed_value = _parse_value(record["dato"], definition)
        if observed_date in values:
            if values[observed_date] != observed_value:
                raise SieParseError(
                    f"series {series_id} repeats a date with a different value"
                )
            continue
        values[observed_date] = observed_value

    observations = tuple(
        SieObservation(date=observed_date, value=values[observed_date])
        for observed_date in sorted(values)
    )
    return SieSeries(
        code=definition.code,
        series_id=series_id,
        title=title,
        observations=observations,
    )


def parse_sie_response(content: bytes, *, source_file: str = "") -> SieResponse:
    """Parse and validate one official Banxico SIE JSON response."""
    if type(content) is not bytes:
        raise TypeError("content must be bytes")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        raise SieParseError("the Banxico SIE response is not valid UTF-8") from None
    try:
        payload: object = json.loads(text, parse_constant=_reject_json_constant)
    except (json.JSONDecodeError, RecursionError):
        raise SieParseError("the Banxico SIE response is not valid JSON") from None

    root = _require_mapping(payload, "the Banxico SIE response root is not an object")
    bmx = _require_mapping(root.get("bmx"), "the Banxico SIE response has no bmx object")
    raw_series = _require_list(bmx.get("series"), "the Banxico SIE response has no series list")
    if not raw_series:
        raise SieParseError("the Banxico SIE response has no series")

    seen_ids: set[str] = set()
    by_code: dict[str, SieSeries] = {}
    for raw in raw_series:
        parsed = _parse_series(raw, seen_ids)
        by_code[parsed.code] = parsed

    for definition in SERIES:
        if definition.series_id not in seen_ids:
            raise SieParseError(f"missing series {definition.series_id}")
    return SieResponse(
        series=tuple(by_code[definition.code] for definition in SERIES),
        source_file=source_file,
        source_sha256=sha256(content).hexdigest(),
    )


def sie_url(start: date, end: date) -> str:
    """Build the official SIE data URL for the three reviewed series."""
    if type(start) is not date or type(end) is not date:
        raise TypeError("start and end must be date objects")
    if start > end:
        raise ValueError("start must not follow end")
    ids = ",".join(item.series_id for item in SERIES)
    return f"{SIE_SERIES_URL}/{ids}/datos/{start.isoformat()}/{end.isoformat()}"


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def fetch_sie(
    client: httpx.Client,
    token: SecretStr,
    start: date,
    end: date,
) -> bytes:
    """Fetch one response, sending the token only in the Bmx-Token header."""
    if not isinstance(token, SecretStr):
        raise TypeError("token must be a SecretStr")
    secret = token.get_secret_value()
    if not secret:
        raise SieFetchError("the Banxico SIE token is empty")
    # httpx puts an invalid header value in its error, so it never receives one.
    if _TOKEN_PATTERN.fullmatch(secret) is None:
        raise SieFetchError("the Banxico SIE token has an invalid format")
    url = sie_url(start, end)
    headers = {"Bmx-Token": secret, "Accept": "application/json"}

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = client.request(
                "GET",
                url,
                headers=headers,
                timeout=SIE_TIMEOUT_SECONDS,
                follow_redirects=False,
            )
        except httpx.TransportError:
            if attempt == MAX_ATTEMPTS:
                raise SieFetchError(
                    "the Banxico SIE request failed at the transport level"
                ) from None
            _sleep(_RETRY_DELAY_SECONDS[attempt - 1])
            continue
        except httpx.RequestError:
            raise SieFetchError("the Banxico SIE request could not be sent") from None

        status = response.status_code
        if status == 200:
            return response.content
        if 300 <= status <= 399:
            raise SieFetchError(
                f"the Banxico SIE redirect was refused (HTTP {status})",
                status_code=status,
            )
        if status == 429 or 500 <= status <= 599:
            if attempt == MAX_ATTEMPTS:
                raise SieFetchError(
                    f"the Banxico SIE request failed with HTTP {status}",
                    status_code=status,
                ) from None
            _sleep(_RETRY_DELAY_SECONDS[attempt - 1])
            continue
        if status == 400:
            raise SieFetchError(
                "the Banxico SIE request was rejected (HTTP 400: bad token or parameters)",
                status_code=status,
            )
        if status == 404:
            raise SieFetchError(
                "the Banxico SIE series was not found (HTTP 404)",
                status_code=status,
            )
        raise SieFetchError(
            f"the Banxico SIE request failed with HTTP {status}",
            status_code=status,
        )
    raise AssertionError("retry loop exited without a response or an error")


def _twelve_months_before(value: date) -> date:
    return date(value.year - 1, value.month, value.day)


def _round_half_even_18(value: Fraction) -> Decimal:
    scale = 10**18
    rounded = round(value * scale)
    with localcontext() as context:
        context.prec = 60
        return Decimal(rounded).scaleb(-18)


def annual_inflation(inpc: SieSeries) -> tuple[AnnualInflation, ...]:
    """Calculate INPC / INPC twelve months before - 1, rounded once to 18 places."""
    if inpc.code != "inpc" or inpc.series_id != "SP1":
        raise ValueError("annual_inflation requires the INPC SP1 series")
    values: dict[date, Decimal | None] = {
        observation.date: observation.value for observation in inpc.observations
    }
    results: list[AnnualInflation] = []
    for observation in inpc.observations:
        if observation.date.day != 1:
            raise ValueError("INPC dates must be the first day of a month")
        if observation.value is None:
            continue
        previous_date = _twelve_months_before(observation.date)
        if previous_date not in values:
            continue
        previous = values[previous_date]
        if previous is None:
            continue
        if previous == 0:
            raise ValueError("INPC base value must not be zero")
        ratio = Fraction(observation.value) / Fraction(previous) - 1
        results.append(
            AnnualInflation(date=observation.date, value=_round_half_even_18(ratio))
        )
    return tuple(results)
