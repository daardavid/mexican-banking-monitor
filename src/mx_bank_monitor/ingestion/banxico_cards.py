"""Read Banxico credit card comparison PDFs from table cells.

The reader takes each row from the PDF table cells, joins wrapped names and URLs,
and keeps money and CAT figures as exact Decimal values. Nothing is stored or
published and the issuer of a card is never guessed.
"""

from __future__ import annotations

import calendar
import contextlib
import csv
import io
import os
import re
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from typing import Any, Final

import pdfplumber

type CardGroup = str

GROUP_ORDER: Final[tuple[CardGroup, ...]] = (
    "classic_up_to_4500",
    "classic_4501_to_8000",
    "classic_8001_to_15000",
    "classic_over_15000",
    "gold",
    "platinum",
)

_FILENAME_GROUPS: Final[dict[str, CardGroup]] = {
    "tarjetasclasicas4500": "classic_up_to_4500",
    "tarjetasclasicas4501_8000": "classic_4501_to_8000",
    "tarjetasclasicas8001_15000": "classic_8001_to_15000",
    "tarjetasclasicas15000": "classic_over_15000",
    "tarjetasoro": "gold",
    "tarjetasplatino": "platinum",
}

_TITLE_MARKERS: Final[tuple[tuple[str, str], ...]] = (
    (
        "classic_up_to_4500",
        "comparativo de tarjetas clasicas y basicas con limite de credito "
        "menor o igual a 4,500 pesos",
    ),
    (
        "classic_4501_to_8000",
        "comparativo de tarjetas clasicas y basicas con limite de credito "
        "mayor a 4,500 pesos y menor o igual a 8,000 pesos",
    ),
    (
        "classic_8001_to_15000",
        "comparativo de tarjetas clasicas y basicas con limite de credito "
        "mayor a 8,000 pesos y menor o igual a 15,000 pesos",
    ),
    (
        "classic_over_15000",
        "comparativo de tarjetas clasicas y basicas con limite de credito de mas de 15,000 pesos",
    ),
    ("gold", "comparativo de tarjetas oro"),
    ("platinum", "comparativo de tarjetas platino"),
)

_MONTHS: Final[dict[str, int]] = {
    "enero": 1,
    "febrero": 2,
    "marzo": 3,
    "abril": 4,
    "mayo": 5,
    "junio": 6,
    "julio": 7,
    "agosto": 8,
    "septiembre": 9,
    "octubre": 10,
    "noviembre": 11,
    "diciembre": 12,
}

_WHITESPACE_RE: Final = re.compile(r"\s+")
_DATA_MONTH_RE: Final = re.compile(r"datos\s+a\s+([a-z]+)\s+de\s+(\d{4})")
_QUERY_SUFFIX_RE: Final = re.compile(r"[?#]")
_POSITION_RE: Final = re.compile(r"^(?:0|[1-9]\d*)$")
_PLAIN_FEE_RE: Final = re.compile(r"^(?:0|[1-9]\d*)$")
_COMMA_FEE_RE: Final = re.compile(r"^[1-9]\d{0,2}(?:,\d{3})+$")
_CAT_RE: Final = re.compile(r"^(?:0|[1-9]\d*)\.\d$")
_TEXT_ROW_RE: Final = re.compile(r"^\s*(\d+)\s+.+\s+([\d,]+)\s+(\d+\.\d+)\s*$")
_URL_RE: Final = re.compile(r"^(?:https?://|www\.)\S+$")

_HEADER_FRAGMENTS: Final = frozenset(
    {
        "pos.",
        "pos",
        "nombre de la tarjeta",
        "informes",
        "comision por",
        "administracion de",
        "tarjeta del titular ($)",
        "cat publicidad (%)",
        "cat publicidad",
        "cat",
        "publicidad (%)",
        "(%)",
        "comision por administracion de tarjeta del titular ($)",
        "nombre de la tarjeta informes comision por administracion de tarjeta "
        "del titular ($) cat publicidad (%)",
    }
)

_CSV_HEADER: Final[tuple[str, ...]] = (
    "data_month",
    "card_group",
    "position",
    "card_name",
    "information_url",
    "annual_fee_mxn",
    "advertised_cat_percent",
    "source_file",
    "source_sha256",
    "source_page",
)


class CardsError(Exception):
    """A structured failure to read or validate a cards file."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class RawTableRow:
    """One raw table row with its page and extracted cells."""

    page: int
    cells: tuple[str | None, ...]


@dataclass(frozen=True, slots=True)
class RawCardsDocument:
    """Raw page text and table cells extracted from one PDF."""

    filename: str
    sha256: str
    page_texts: tuple[str, ...]
    table_rows: tuple[RawTableRow, ...]


@dataclass(frozen=True, slots=True)
class CardsRow:
    """One validated card row."""

    position: int
    card_name: str
    information_url: str
    annual_fee_mxn: Decimal
    advertised_cat_percent: Decimal
    source_page: int


@dataclass(frozen=True, slots=True)
class CardsFile:
    """One validated cards comparison file."""

    card_group: CardGroup
    data_month: str
    filename: str
    sha256: str
    rows: tuple[CardsRow, ...]


def _fold(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _normalize_space(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text).strip()


def _filename_group(filename: str) -> CardGroup:
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    base = _QUERY_SUFFIX_RE.split(base, maxsplit=1)[0]
    folded = _fold(base).strip()
    if not folded.endswith(".pdf"):
        raise CardsError(
            "filename_group_mismatch",
            f"Filename does not name a known card group: {filename!r}",
        )
    stem = _WHITESPACE_RE.sub("", folded[:-4])
    group = _FILENAME_GROUPS.get(stem)
    if group is None:
        raise CardsError(
            "filename_group_mismatch",
            f"Filename does not name a known card group: {filename!r}",
        )
    return group


def card_pdf_filenames() -> tuple[str, ...]:
    """Return the six decoded PDF filenames in the canonical group order."""
    explicit = (
        "TarjetasClásicas4500.pdf",
        "TarjetasClásicas4501_8000.pdf",
        "TarjetasOro.pdf",
        "TarjetasPlatino.pdf",
    )
    names: dict[CardGroup, str] = {}
    for filename in explicit:
        names[_filename_group(filename)] = filename
    for stem, group in _FILENAME_GROUPS.items():
        if group in names:
            continue
        prefix = "tarjetasclasicas"
        if not stem.startswith(prefix):
            raise CardsError(
                "filename_group_mismatch",
                f"Cannot derive a decoded filename for card group: {group}",
            )
        names[group] = "TarjetasClásicas" + stem[len(prefix) :] + ".pdf"
    return tuple(names[group] for group in GROUP_ORDER)


CARD_PDF_FILENAMES: Final = card_pdf_filenames()


def _title_group(page_texts: Sequence[str]) -> CardGroup:
    text = _normalize_space(_fold(" ".join(page_texts)))
    matches = [
        group
        for group, marker in _TITLE_MARKERS
        if re.search(re.escape(marker) + r"(?=\.|$)", text) is not None
    ]
    if len(matches) != 1:
        raise CardsError(
            "unknown_title_or_group",
            f"Title does not name one known card group: {matches!r}",
        )
    return matches[0]


def _data_month(page_texts: Sequence[str]) -> str:
    text = _normalize_space(_fold(" ".join(page_texts)))
    found = set(_DATA_MONTH_RE.findall(text))
    if len(found) != 1:
        raise CardsError(
            "data_month_missing",
            f"Expected one 'Datos a <mes> de <año>', found {sorted(found)!r}",
        )
    month_name, year_text = found.pop()
    month = _MONTHS.get(month_name)
    if month is None:
        raise CardsError(
            "data_month_missing",
            f"Title month is not recognized: {month_name!r}",
        )
    year = int(year_text)
    last_day = calendar.monthrange(year, month)[1]
    return date(year, month, last_day).isoformat()


def extract_cards_pdf(content: bytes, filename: str) -> RawCardsDocument:
    """Extract page text and table cells from one Banxico comparison PDF."""
    digest = sha256(content).hexdigest()
    try:
        document = pdfplumber.open(io.BytesIO(content))
    except Exception as error:
        raise CardsError("file_corrupt", f"PDF could not be opened: {error}") from error
    page_texts: list[str] = []
    table_rows: list[RawTableRow] = []
    try:
        with document:
            for page_number, page in enumerate(document.pages, start=1):
                page_texts.append(page.extract_text() or "")
                raw_tables: list[list[list[Any]]] = page.extract_tables() or []
                for table in raw_tables:
                    for row in table:
                        cells = tuple(None if cell is None else str(cell) for cell in row)
                        table_rows.append(RawTableRow(page=page_number, cells=cells))
    except CardsError:
        raise
    except Exception as error:
        raise CardsError("file_corrupt", f"PDF could not be read: {error}") from error
    return RawCardsDocument(
        filename=filename,
        sha256=digest,
        page_texts=tuple(page_texts),
        table_rows=tuple(table_rows),
    )


def _normalize_cells(cells: Iterable[str | None]) -> list[str]:
    return [_normalize_space(_fold(cell)) for cell in cells if cell is not None and cell.strip()]


def _is_header_row(cells: Sequence[str | None]) -> bool:
    parts = _normalize_cells(cells)
    if not parts:
        return True
    return all(part in _HEADER_FRAGMENTS for part in parts)


def _is_notes_row(cells: Sequence[str | None]) -> bool:
    non_empty = [cell for cell in cells if cell is not None and cell.strip()]
    if not non_empty:
        return False
    first = _fold(non_empty[0].strip())
    return first.startswith("notas relacionadas con la tabla") and len(non_empty) == 1


def _join_name(value: str) -> str:
    return _normalize_space(" ".join(part.strip() for part in value.splitlines()))


def _join_url(value: str) -> str:
    return "".join(part.strip() for part in value.splitlines()).strip()


def _parse_fee(raw: str, locator: str) -> Decimal:
    if _PLAIN_FEE_RE.fullmatch(raw) is None and _COMMA_FEE_RE.fullmatch(raw) is None:
        raise CardsError(
            "row_invalid",
            f"Fee is not a whole-peso amount at {locator}: {raw!r}",
        )
    try:
        value = Decimal(raw.replace(",", ""))
    except InvalidOperation as error:
        raise CardsError(
            "row_invalid",
            f"Fee is not a valid number at {locator}: {raw!r}",
        ) from error
    if value < 0:
        raise CardsError("row_invalid", f"Fee is negative at {locator}: {raw!r}")
    return value


def _parse_cat(raw: str, locator: str) -> Decimal:
    if _CAT_RE.fullmatch(raw) is None:
        raise CardsError(
            "row_invalid",
            f"CAT is not a positive one-decimal percent at {locator}: {raw!r}",
        )
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise CardsError(
            "row_invalid",
            f"CAT is not a valid number at {locator}: {raw!r}",
        ) from error
    if value <= 0:
        raise CardsError(
            "row_invalid",
            f"CAT is not greater than zero at {locator}: {raw!r}",
        )
    return value


def _parse_row(raw_row: RawTableRow) -> CardsRow:
    cells = [cell for cell in raw_row.cells if cell is not None and cell.strip()]
    locator = f"page {raw_row.page}"
    if len(cells) != 5:
        raise CardsError(
            "row_invalid",
            f"Expected position, name, URL, fee, and CAT at {locator}",
        )
    position_text, name_text, url_text, fee_text, cat_text = cells
    position_clean = position_text.strip()
    if _POSITION_RE.fullmatch(position_clean) is None:
        raise CardsError(
            "row_invalid",
            f"Position is not a whole number at {locator}: {position_clean!r}",
        )
    card_name = _join_name(name_text)
    if not card_name:
        raise CardsError("row_invalid", f"Card name is empty at {locator}")
    information_url = _join_url(url_text)
    if _URL_RE.fullmatch(information_url) is None:
        raise CardsError(
            "row_invalid",
            f"Information URL is not a web address at {locator}: {information_url!r}",
        )
    fee = _parse_fee(fee_text.strip(), locator)
    cat = _parse_cat(cat_text.strip(), locator)
    return CardsRow(
        position=int(position_clean),
        card_name=card_name,
        information_url=information_url,
        annual_fee_mxn=fee,
        advertised_cat_percent=cat,
        source_page=raw_row.page,
    )


def _text_rows(page_texts: Sequence[str]) -> list[tuple[str, str, str]]:
    """Return (position, fee, CAT) of each row line printed before the notes."""
    found: list[tuple[str, str, str]] = []
    for text in page_texts:
        for line in text.splitlines():
            stripped = line.strip()
            if _fold(stripped).startswith("notas relacionadas"):
                return found
            match = _TEXT_ROW_RE.fullmatch(line)
            if match is not None:
                position, fee, cat = match.groups()
                found.append((position, fee.replace(",", ""), cat))
    raise CardsError(
        "table_end_missing",
        "Text has no 'Notas relacionadas' after the table; the table may be cut",
    )


def build_cards_file(raw: RawCardsDocument) -> CardsFile:
    """Validate one raw document and build its rows."""
    group = _title_group(raw.page_texts)
    filename_group = _filename_group(raw.filename)
    if group != filename_group:
        raise CardsError(
            "filename_group_mismatch",
            f"{raw.filename}: filename group {filename_group} does not match title group {group}",
        )
    month = _data_month(raw.page_texts)
    rows: list[CardsRow] = []
    seen_names: set[str] = set()
    for raw_row in raw.table_rows:
        if _is_header_row(raw_row.cells) or _is_notes_row(raw_row.cells):
            continue
        row = _parse_row(raw_row)
        if row.card_name in seen_names:
            raise CardsError(
                "duplicate_card_name",
                f"{raw.filename}: repeated card name {row.card_name!r} on page {row.source_page}",
            )
        seen_names.add(row.card_name)
        rows.append(row)
    if not rows:
        raise CardsError("empty", f"{raw.filename}: table has no card rows")
    for expected, row in enumerate(rows, start=1):
        if row.position != expected:
            raise CardsError(
                "positions_invalid",
                f"{raw.filename}: positions are not 1..n without gaps; expected "
                f"{expected} but found {row.position}",
            )
    for previous, current in pairwise(rows):
        if current.advertised_cat_percent < previous.advertised_cat_percent:
            raise CardsError(
                "cat_not_ascending",
                f"{raw.filename}: CAT is not ascending from position "
                f"{previous.position} to {current.position}",
            )
    text_rows = _text_rows(raw.page_texts)
    table_rows = [
        (str(row.position), str(row.annual_fee_mxn), str(row.advertised_cat_percent))
        for row in rows
    ]
    if text_rows != table_rows:
        raise CardsError(
            "text_rows_mismatch",
            f"{raw.filename}: position, fee, and CAT of the {len(rows)} table rows do not "
            f"equal the {len(text_rows)} row lines of the page text",
        )
    return CardsFile(
        card_group=group,
        data_month=month,
        filename=raw.filename,
        sha256=raw.sha256,
        rows=tuple(rows),
    )


def validate_cards_folder(files: Iterable[CardsFile]) -> tuple[CardsFile, ...]:
    """Check that the folder has all six groups once with one data month."""
    items = list(files)
    if not items:
        raise CardsError(
            "missing_group",
            f"folder has no card files; missing groups: {', '.join(GROUP_ORDER)}",
        )
    unknown = sorted({item.card_group for item in items if item.card_group not in GROUP_ORDER})
    if unknown:
        raise CardsError(
            "unknown_title_or_group",
            f"folder has unknown card groups: {', '.join(unknown)}",
        )
    counts = Counter(item.card_group for item in items)
    repeated = [group for group in GROUP_ORDER if counts[group] > 1]
    if repeated:
        raise CardsError(
            "repeated_group",
            f"folder has repeated card groups: {', '.join(repeated)}",
        )
    missing = [group for group in GROUP_ORDER if counts[group] == 0]
    if missing:
        raise CardsError(
            "missing_group",
            f"folder is missing card groups: {', '.join(missing)}",
        )
    months = sorted({item.data_month for item in items})
    if len(months) > 1:
        raise CardsError(
            "data_month_mismatch",
            f"files have different data months: {', '.join(months)}",
        )
    return tuple(sorted(items, key=lambda item: GROUP_ORDER.index(item.card_group)))


def iter_cards_csv_rows(files: Iterable[CardsFile]) -> Iterable[dict[str, str]]:
    """Yield CSV rows ordered by card group and position."""
    ordered = sorted(
        files,
        key=lambda item: (
            GROUP_ORDER.index(item.card_group)
            if item.card_group in GROUP_ORDER
            else len(GROUP_ORDER),
            item.card_group,
        ),
    )
    for item in ordered:
        for row in sorted(item.rows, key=lambda value: value.position):
            yield {
                "data_month": item.data_month,
                "card_group": item.card_group,
                "position": str(row.position),
                "card_name": row.card_name,
                "information_url": row.information_url,
                "annual_fee_mxn": str(row.annual_fee_mxn),
                "advertised_cat_percent": str(row.advertised_cat_percent),
                "source_file": item.filename,
                "source_sha256": item.sha256,
                "source_page": str(row.source_page),
            }


def write_cards_csv(path: Path, files: Iterable[CardsFile]) -> None:
    """Write the cards CSV atomically in UTF-8."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=_CSV_HEADER)
            writer.writeheader()
            for row in iter_cards_csv_rows(files):
                writer.writerow(row)
        os.replace(temporary_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temporary_path.unlink(missing_ok=True)
        raise
