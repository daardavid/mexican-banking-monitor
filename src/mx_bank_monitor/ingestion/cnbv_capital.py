"""Read monthly CNBV capital tables from ICAP PDFs and bulletins.

Every readable table is parsed from its own column header. Financial values
stay exact Decimal values; this module never computes money or ratios with
inexact binary numbers.
"""

from __future__ import annotations

import ctypes
import io
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from numbers import Real
from types import MappingProxyType
from typing import Any, Final, Literal

import openpyxl  # type: ignore[import-untyped]
import pdfplumber
import pypdfium2  # type: ignore[import-untyped]
import pypdfium2.raw as pdfium_raw  # type: ignore[import-untyped]

type CapitalKind = Literal["pdf", "bulletin"]
type CapitalStatus = Literal["verified_two_files", "single_file", "conflict"]

_TOTAL_CODE: Final = "banca_multiple_total"
_SPACE_RE: Final = re.compile(r"\s+")
_TRAILING_FOOTNOTE_RE: Final = re.compile(r"\s*\d+\s*/\s*$")
_TRAILING_STAR_RE: Final = re.compile(r"\s*\*+\s*$")
_CIFRAS_RE: Final = re.compile(r"cifras\s+al\b", re.IGNORECASE)
_PERIOD_RE: Final = re.compile(
    r"cifras\s+al\s+\d{1,2}\s+de\s+([^\W\d_]+)(?:\s+de)?\s+(20\d{2})",
    re.IGNORECASE,
)
_COMPACT_PERIOD_RE: Final = re.compile(
    r"cifrasal\d{1,2}de([^\W\d_]+?)(?:de)?(20\d{2})", re.IGNORECASE
)
# The only text without numbers that stands between the header and the first bank.
_HEADER_FRAGMENT_RE: Final = re.compile(
    r"(?:(?:instituci[oó]n|categor[ií]a|%|\d\s*/)\s*)+", re.IGNORECASE
)
_CATEGORIES: Final = frozenset({"I", "II", "III", "IV", "V"})
_CELL_GAP: Final = Decimal(6)
_BASELINE_GAP: Final = Decimal("0.6")
_FILENAME_PERIOD_RE: Final = re.compile(
    r"(20\d{2}(?:0[1-9]|1[0-2]))\.(?:pdf|xlsx)$", re.IGNORECASE
)
_MONTHS: Final[Mapping[str, int]] = MappingProxyType(
    {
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
)
_NUMBER_RE: Final = re.compile(r"^-?(?:\d{1,3}(?:,\d{3})*|\d+)\.\d{2}$")
_NUMERIC_LIKE_RE: Final = re.compile(r"^[+-]?[\d,]+(?:\.\d+)?%?$")
_HEADER_KEY_RE: Final = re.compile(r"^(CCF|CCB|ICAP)(?![A-Z])")
_FOOTER_MARK_RE: Final = re.compile(r"^\d+\s*/\s*[^\W\d_]")
# A raised footnote number can be a line of its own next to a bank name.
_LONE_MARK_RE: Final = re.compile(r"^(?:\d+\s*/\s*)+$")
_LINE_TOLERANCE: Final = Decimal("2.5")
_TOLERANCE: Final = Decimal("0.005")

# Printed name -> institution code of config/institutions.yml.
BANK_INSTITUTION_CODES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "BBVA México": "bbva_mexico",
        "Banorte": "banorte",
        "Banco Azteca": "banco_azteca",
        "Banregio": "banregio",
        "Banamex": "banamex",
        "Santander": "santander",
        "HSBC": "hsbc",
        "Banco del Bajío": "banco_del_bajio",
        "Inbursa": "inbursa",
        "Banca Mifel": "banca_mifel",
        "Scotiabank": "scotiabank",
        "Invex": "invex",
        "Bansí": "bansi",
        "Afirme": "afirme",
        "American Express": "american_express",
        "Bank of America": "bank_of_america",
        "MUFG Bank": "mufg_bank",
        "J.P. Morgan": "jp_morgan",
        "Monex": "monex",
        "Ve por Más": "ve_por_mas",
        "Citi México": "citi_mexico",
        "Credit Suisse": "credit_suisse",
        "Kapital": "kapital",
        "Barclays": "barclays",
        "Compartamos": "compartamos",
        "Multiva": "multiva",
        "Actinver": "actinver",
        "Intercam Banco": "intercam_banco",
        "Bancoppel": "bancoppel",
        "Ualá": "uala",
        "BIAfirme": "biafirme",
        "Consubanco": "consubanco",
        "Volkswagen Bank": "volkswagen_bank",
        "CIBanco": "cibanco",
        "Banco Base": "banco_base",
        "Bankaool": "bankaool",
        "Pagatodo": "pagatodo",
        "Banfeliz": "banfeliz",
        "Inmobiliario Mexicano": "inmobiliario_mexicano",
        "Dondé Banco": "donde_banco",
        "Bancrea": "bancrea",
        "Covalto": "covalto",
        "ICBC": "icbc",
        "Sabadell": "sabadell",
        "Shinhan": "shinhan",
        "Mizuho Bank": "mizuho_bank",
        "Bank of China": "bank_of_china",
        "Banco S3": "banco_s3",
        "KEB Hana México": "keb_hana_mexico",
        "BNP Paribas México": "bnp_paribas_mexico",
        "Banco Bineo": "banco_bineo",
        "Hey Banco": "hey_banco",
        "Openbank": "openbank",
        "Revolut Bank": "revolut_bank",
        "Banco Plata": "banco_plata",
        "Nubank": "nubank",
        "Total Banca Múltiple": _TOTAL_CODE,
        "BanCoppel": "bancoppel",
        "Finterra": "covalto",
        "Banco Covalto (antes: Finterra)": "covalto",
        "Banco Covalto (antes:Finterra)": "covalto",
        "Banco Covalto(antes:Finterra)": "covalto",
        "Banco Covalto": "covalto",
        "Autofin": "kapital",
        "Kapital (Antes Autofin)": "kapital",
        "Forjadores": "banfeliz",
        "Banfeliz (Antes Forjadores)": "banfeliz",
        "ABC Capital": "uala",
        "Banco Ualá": "uala",
        "Deutsche Bank": "citi_mexico",
        "CBM Banco": "citi_mexico",
        "Openbank México": "openbank",
    }
)


def _compact(text: str) -> str:
    return _SPACE_RE.sub("", text).casefold()


# Some PDFs separate every letter, so their names can only be compared without spaces.
_NAMES_WITHOUT_SPACES: Final[Mapping[str, str]] = MappingProxyType(
    {_compact(name): name for name in BANK_INSTITUTION_CODES}
)


class CapitalTableError(Exception):
    """A structured failure to read or reconcile a capital table."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class CapitalRow:
    """One normalized bank row from one source file."""

    source_label: str
    institution_code: str | None
    ccf: Decimal
    ccb: Decimal
    icap: Decimal
    category: str | None
    locator: str


@dataclass(frozen=True, slots=True)
class CapitalTable:
    """One parsed monthly table, keeping its source identity."""

    period: str
    kind: CapitalKind
    filename: str
    sha256: str
    rows: tuple[CapitalRow, ...]


@dataclass(frozen=True, slots=True)
class CapitalObservation:
    """Where one source file reported a reconciled bank row."""

    filename: str
    sha256: str
    locator: str
    kind: CapitalKind


@dataclass(frozen=True, slots=True)
class CapitalReconciledRow:
    """One kept value with the provenance of every agreeing file."""

    source_label: str
    institution_code: str | None
    ccf: Decimal
    ccb: Decimal
    icap: Decimal
    category: str | None
    locator: str
    sha256: str
    observations: tuple[CapitalObservation, ...]

    @property
    def bank_label(self) -> str:
        return self.source_label

    @property
    def bank_code(self) -> str:
        return _TOTAL_CODE if self.institution_code is None else self.institution_code

    @property
    def files(self) -> tuple[str, ...]:
        return tuple(item.filename for item in self.observations)

    @property
    def locators(self) -> tuple[str, ...]:
        return tuple(item.locator for item in self.observations)

    @property
    def sha256s(self) -> tuple[str, ...]:
        return tuple(item.sha256 for item in self.observations)


@dataclass(frozen=True, slots=True)
class CapitalMonth:
    """Reconciled state of one month."""

    period: str
    status: CapitalStatus
    files: tuple[str, ...]
    rows: tuple[CapitalReconciledRow, ...]
    differences: tuple[str, ...] = ()
    # Rows that two files print with different numbers. They never carry a value downstream.
    disputed: tuple[CapitalReconciledRow, ...] = ()

    @property
    def values(self) -> tuple[CapitalReconciledRow, ...]:
        return self.rows


@dataclass(frozen=True, slots=True)
class _Word:
    text: str
    x0: Decimal
    x1: Decimal
    y: Decimal


@dataclass(slots=True)
class _Line:
    page: int
    number: int
    y: Decimal
    words: list[_Word]


@dataclass(frozen=True, slots=True)
class _BulletinHeader:
    key_by_column: Mapping[int, str]
    min_column: int
    max_column: int


def normalize_bank_name(raw: str) -> str:
    """Normalize spaces, trailing footnote markers, and trailing stars."""
    name = _SPACE_RE.sub(" ", raw).strip()
    while True:
        updated = _TRAILING_STAR_RE.sub("", name)
        updated = _TRAILING_FOOTNOTE_RE.sub("", updated).strip()
        updated = _SPACE_RE.sub(" ", updated).strip()
        if updated == name:
            return name
        name = updated


def _period_from_filename(filename: str) -> str:
    base = filename.replace("\\", "/").rsplit("/", 1)[-1]
    match = _FILENAME_PERIOD_RE.search(base)
    if match is None:
        raise CapitalTableError(
            "period_mismatch", f"Filename has no covered month: {filename!r}"
        )
    return match.group(1)


def _fold_month(raw: str) -> str:
    decomposed = unicodedata.normalize("NFKD", raw.casefold())
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def _period_from_text(text: str) -> str | None:
    normalized = _SPACE_RE.sub(" ", text).strip()
    match = _PERIOD_RE.search(normalized) or _COMPACT_PERIOD_RE.search(_compact(text))
    if match is None:
        if _CIFRAS_RE.search(normalized) is not None:
            raise CapitalTableError(
                "period_mismatch", f"Covered period text is not recognized: {normalized!r}"
            )
        return None
    month = _MONTHS.get(_fold_month(match.group(1)))
    if month is None:
        raise CapitalTableError(
            "period_mismatch", f"Covered period month is not recognized: {normalized!r}"
        )
    return f"{match.group(2)}{month:02d}"


def _coord(value: object) -> Decimal:
    return Decimal(str(value))


def _extract_pdf_lines(content: bytes) -> list[_Line]:
    lines: list[_Line] = []
    try:
        document = pdfplumber.open(io.BytesIO(content))
    except Exception as error:
        raise CapitalTableError(
            "file_corrupt", f"PDF could not be opened: {error}"
        ) from error
    try:
        with document:
            for page_number, page in enumerate(document.pages, start=1):
                raw_words: list[dict[str, Any]] = page.extract_words(
                    x_tolerance=1.5, y_tolerance=2, keep_blank_chars=True
                )
                words: list[_Word] = []
                for raw in raw_words:
                    text = str(raw.get("text", "")).strip()
                    if not text:
                        continue
                    words.append(
                        _Word(
                            text=text,
                            x0=_coord(raw["x0"]),
                            x1=_coord(raw["x1"]),
                            y=(_coord(raw["top"]) + _coord(raw["bottom"])) / 2,
                        )
                    )
                lines.extend(_group_lines(words, page_number))
    except CapitalTableError:
        raise
    except Exception as error:
        raise CapitalTableError(
            "file_corrupt", f"PDF could not be read: {error}"
        ) from error
    return lines


type _Character = tuple[Decimal, Decimal, Decimal, str]  # Baseline, left, right, text.


def _extract_letter_spaced_lines(content: bytes) -> list[_Line]:
    """Read the characters one by one and join those of a cell, without any space.

    In some months pdfplumber returns each letter as a word. A gap wider than ``_CELL_GAP``
    separates two cells. Coordinates only decide what belongs together, never a value.
    """
    lines: list[_Line] = []
    document = pypdfium2.PdfDocument(content)
    try:
        for page_number, page in enumerate(document, start=1):
            text_page = page.get_textpage()
            height = page.get_height()
            characters: list[_Character] = []
            for index in range(text_page.count_chars()):
                character = chr(pdfium_raw.FPDFText_GetUnicode(text_page, index))
                if not character.strip():
                    continue
                left, right, bottom, top = (ctypes.c_double() for _ in range(4))
                x, y = ctypes.c_double(), ctypes.c_double()
                pdfium_raw.FPDFText_GetCharBox(text_page, index, left, right, bottom, top)
                pdfium_raw.FPDFText_GetCharOrigin(text_page, index, x, y)
                characters.append(
                    (
                        _coord(height - y.value),
                        _coord(left.value),
                        _coord(right.value),
                        character,
                    )
                )
            baselines: list[list[_Character]] = []
            for item in sorted(characters):
                if baselines and item[0] - baselines[-1][0][0] <= _BASELINE_GAP:
                    baselines[-1].append(item)
                else:
                    baselines.append([item])
            words: list[_Word] = []
            for baseline in baselines:
                cells: list[list[_Character]] = []
                for item in sorted(baseline, key=lambda value: value[1]):
                    if cells and item[1] - cells[-1][-1][2] <= _CELL_GAP:
                        cells[-1].append(item)
                    else:
                        cells.append([item])
                words.extend(
                    _Word(
                        text="".join(value[3] for value in cell),
                        x0=cell[0][1],
                        x1=cell[-1][2],
                        y=cell[0][0],
                    )
                    for cell in cells
                )
            # A raised footnote number would separate a bank name from its values.
            cells_only = [word for word in words if _LONE_MARK_RE.fullmatch(word.text) is None]
            lines.extend(_group_lines(cells_only, page_number))
    finally:
        document.close()
    return lines


def _group_lines(words: Iterable[_Word], page_number: int) -> list[_Line]:
    lines: list[_Line] = []
    for word in sorted(words, key=lambda item: (item.y, item.x0)):
        if lines and abs(lines[-1].y - word.y) <= _LINE_TOLERANCE:
            lines[-1].words.append(word)
        else:
            lines.append(_Line(page=page_number, number=len(lines) + 1, y=word.y, words=[word]))
    return lines


def _line_words(line: _Line) -> list[_Word]:
    return sorted(line.words, key=lambda item: (item.x0, item.x1))


def _line_text(line: _Line) -> str:
    return _SPACE_RE.sub(" ", " ".join(word.text for word in _line_words(line))).strip()


def _header_key(text: str) -> str | None:
    match = _HEADER_KEY_RE.match(text.strip().upper())
    return None if match is None else match.group(1)


type _HeaderKeys = tuple[tuple[str, Decimal], ...]


def _middle(word: _Word) -> Decimal:
    return (word.x0 + word.x1) / 2


def _find_pdf_header(lines: list[_Line]) -> tuple[int, _HeaderKeys] | None:
    """Return the header line and the columns with their horizontal middle, left to right."""
    for index, line in enumerate(lines):
        ordered = _line_words(line)
        matches = [(_header_key(word.text), _middle(word)) for word in ordered]
        keys = [(key, x0) for key, x0 in matches if key is not None]
        if len(keys) == 3 and len({key for key, _ in keys}) == 3:
            return index, tuple(sorted(keys, key=lambda item: item[1]))
    return None


def _has_header_token(line: _Line) -> bool:
    return any(_header_key(word.text) is not None for word in line.words)


def _has_number_token(line: _Line) -> bool:
    return any(_NUMERIC_LIKE_RE.fullmatch(word.text) is not None for word in line.words)


def _has_decimal_token(line: _Line) -> bool:
    return any(_NUMBER_RE.fullmatch(word.text) is not None for word in line.words)


def _is_footer_line(text: str) -> bool:
    stripped = text.strip()
    if _FOOTER_MARK_RE.match(stripped) is not None:
        return True
    lowered = _fold_month(stripped)
    return lowered.startswith(("pag.", "pag ", "pagina"))


def _ensure_order(ccf: Decimal, ccb: Decimal, icap: Decimal, locator: str) -> None:
    if not (ccf <= ccb <= icap):
        raise CapitalTableError(
            "order_violated",
            f"CCF <= CCB <= ICAP does not hold at {locator}: {ccf}, {ccb}, {icap}",
        )


def _build_row(
    raw_name: str,
    values: Mapping[str, Decimal],
    category: str | None,
    locator: str,
    seen_codes: set[str],
) -> CapitalRow:
    label = normalize_bank_name(raw_name)
    if not label:
        raise CapitalTableError("row_not_recognized", f"Bank name is blank at {locator}")
    if label not in BANK_INSTITUTION_CODES:
        label = _NAMES_WITHOUT_SPACES.get(_compact(label), label)
    code = BANK_INSTITUTION_CODES.get(label)
    if code is None:
        raise CapitalTableError("unknown_bank", f"Unknown bank {label!r} at {locator}")
    if code in seen_codes:
        raise CapitalTableError(
            "duplicate_bank", f"Duplicate bank {label!r} ({code}) at {locator}"
        )
    seen_codes.add(code)
    ccf = values["CCF"]
    ccb = values["CCB"]
    icap = values["ICAP"]
    _ensure_order(ccf, ccb, icap, locator)
    cleaned_category = (
        None if category is None else _SPACE_RE.sub(" ", category).strip() or None
    )
    if cleaned_category is not None and cleaned_category not in _CATEGORIES:
        raise CapitalTableError(
            "row_not_recognized", f"Unknown category {cleaned_category!r} at {locator}"
        )
    institution_code = None if code == _TOTAL_CODE else code
    return CapitalRow(
        source_label=label,
        institution_code=institution_code,
        ccf=ccf,
        ccb=ccb,
        icap=icap,
        category=cleaned_category,
        locator=locator,
    )


def _parse_pdf_row(
    line: _Line,
    header_keys: _HeaderKeys,
    locator: str,
    seen_codes: set[str],
) -> CapitalRow:
    words = _line_words(line)
    numbers: list[tuple[int, _Word]] = []
    for index, word in enumerate(words):
        if _NUMBER_RE.fullmatch(word.text) is not None:
            numbers.append((index, word))
        elif _NUMERIC_LIKE_RE.fullmatch(word.text) is not None:
            raise CapitalTableError(
                "row_not_recognized", f"Malformed number {word.text!r} at {locator}"
            )
    if len(numbers) != 3:
        raise CapitalTableError(
            "row_not_recognized",
            f"Expected name, three numbers, and optional category at {locator}",
        )
    indexes = [index for index, _ in numbers]
    if indexes != [indexes[0], indexes[0] + 1, indexes[0] + 2]:
        raise CapitalTableError(
            "row_not_recognized",
            f"Numbers are not a three-number row at {locator}",
        )
    first_number = indexes[0]
    name_words = words[:first_number]
    if not name_words:
        raise CapitalTableError(
            "row_not_recognized", f"Number line has no bank name at {locator}"
        )
    category_words = words[first_number + 3 :]
    raw_name = " ".join(word.text for word in name_words)
    category = " ".join(word.text for word in category_words) if category_words else None
    values: dict[str, Decimal] = {}
    for (key, _), (_, word) in zip(header_keys, numbers, strict=True):
        nearest = min(header_keys, key=lambda column: abs(column[1] - _middle(word)))
        if nearest[0] != key:
            raise CapitalTableError(
                "row_not_recognized", f"{word.text!r} is not under its column at {locator}"
            )
        values[key] = Decimal(word.text.replace(",", ""))
    return _build_row(raw_name, values, category, locator, seen_codes)


def _month_index(period: str) -> int:
    return int(period[:4]) * 12 + int(period[4:])


def _require_total(rows: list[CapitalRow], filename: str) -> None:
    """The total closes the table: without it, banks could be missing in silence."""
    if rows[-1].institution_code is not None:
        raise CapitalTableError(
            "table_incomplete", f"{filename}: the table does not end with the total row"
        )


def parse_capital_pdf(content: bytes, filename: str) -> CapitalTable:
    """Parse one ICAP monthly PDF from exact coordinates and header order."""
    expected = _period_from_filename(filename)
    digest = sha256(content).hexdigest()
    lines = _extract_pdf_lines(content)
    header = _find_pdf_header(lines)
    if header is None:
        spaced_lines = _extract_letter_spaced_lines(content)
        spaced_header = _find_pdf_header(spaced_lines)
        if spaced_header is not None:
            lines, header = spaced_lines, spaced_header
    covered = _period_from_text(" ".join(_line_text(line) for line in lines))
    table_text = (
        header is not None
        or any(_has_header_token(line) for line in lines)
        or any(_has_decimal_token(line) for line in lines)
    )
    if covered is None:
        if not table_text:
            raise CapitalTableError(
                "table_not_readable", f"{filename}: no table text could be read"
            )
        raise CapitalTableError(
            "period_mismatch", f"{filename}: covered period text was not found"
        )
    if covered != expected:
        raise CapitalTableError(
            "period_mismatch",
            f"{filename}: covered period {covered} does not match filename month {expected}",
        )
    if header is None:
        if not table_text:
            raise CapitalTableError(
                "table_not_readable", f"{filename}: no table text could be read"
            )
        raise CapitalTableError(
            "header_not_recognized",
            f"{filename}: CCF, CCB, and ICAP column header was not recognized",
        )
    header_index, header_keys = header
    rows: list[CapitalRow] = []
    seen_codes: set[str] = set()
    started = False
    for line in lines[header_index + 1 :]:
        text = _line_text(line)
        if not text:
            continue
        if _LONE_MARK_RE.fullmatch(text) is not None:
            continue
        if _is_footer_line(text):
            break
        if rows and rows[-1].institution_code is None:
            if _has_decimal_token(line):
                raise CapitalTableError(
                    "row_not_recognized",
                    f"page {line.page}, line {line.number}: numbers after the total row",
                )
            continue
        if not _has_number_token(line):
            if not started and _HEADER_FRAGMENT_RE.fullmatch(text) is not None:
                continue
            raise CapitalTableError(
                "row_not_recognized",
                f"page {line.page}, line {line.number}: line inside table has no "
                f"numbers: {text!r}",
            )
        started = True
        locator = f"page {line.page}, line {line.number}"
        rows.append(_parse_pdf_row(line, header_keys, locator, seen_codes))
    if not rows:
        raise CapitalTableError("empty", f"{filename}: table has no bank rows")
    _require_total(rows, filename)
    return CapitalTable(
        period=covered,
        kind="pdf",
        filename=filename,
        sha256=digest,
        rows=tuple(rows),
    )


def _pull_header_keys(cells: list[object]) -> list[tuple[int, str]]:
    matches: list[tuple[int, str]] = []
    for column, value in enumerate(cells):
        if not isinstance(value, str):
            continue
        normalized = _SPACE_RE.sub(" ", value).strip().upper()
        match = _HEADER_KEY_RE.match(normalized)
        if match is not None:
            matches.append((column, match.group(1)))
    return matches


def _is_bulletin_header_like(cells: list[object]) -> bool:
    for value in cells:
        if not isinstance(value, str):
            continue
        normalized = _SPACE_RE.sub(" ", value).strip().upper()
        folded = _fold_month(normalized)
        if _HEADER_KEY_RE.match(normalized) is not None:
            return True
        if folded in {"INSTITUCION", "CATEGORIA"} or folded.startswith(
            ("INSTITUCION ", "CATEGORIA ")
        ):
            return True
    return False


def _is_empty_cell(value: object) -> bool:
    if value is None:
        return True
    return isinstance(value, str) and not value.strip()


def _cell_decimal(value: object) -> Decimal | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, Real):
        return None
    try:
        number = Decimal(repr(value))
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    return number


def _parse_bulletin_row(
    cells: list[object],
    header: _BulletinHeader,
    row_index: int,
    seen_codes: set[str],
) -> CapitalRow:
    locator = f"Art_121!row {row_index}"
    non_empty = [
        (column, value)
        for column, value in enumerate(cells)
        if not _is_empty_cell(value)
    ]
    if not non_empty:
        raise CapitalTableError("row_not_recognized", f"Empty row at {locator}")
    numeric_columns = set(header.key_by_column)
    name_cells: list[tuple[int, object]] = []
    category_cells: list[tuple[int, object]] = []
    values: dict[str, Decimal] = {}
    for column, value in non_empty:
        if column in numeric_columns:
            number = _cell_decimal(value)
            if number is None:
                raise CapitalTableError(
                    "row_not_recognized",
                    f"Expected a numeric value in column {column + 1} at {locator}",
                )
            values[header.key_by_column[column]] = number
        elif column < header.min_column:
            name_cells.append((column, value))
        elif column > header.max_column:
            category_cells.append((column, value))
        else:
            raise CapitalTableError(
                "row_not_recognized",
                f"Unexpected value in column {column + 1} at {locator}",
            )
    if len(values) != 3:
        raise CapitalTableError(
            "row_not_recognized", f"Expected three numeric values at {locator}"
        )
    if len(name_cells) != 1 or not isinstance(name_cells[0][1], str):
        raise CapitalTableError(
            "row_not_recognized", f"Expected one bank name cell at {locator}"
        )
    if len(category_cells) > 1:
        raise CapitalTableError(
            "row_not_recognized", f"Expected at most one category cell at {locator}"
        )
    category: str | None = None
    if category_cells:
        category_value = category_cells[0][1]
        if not isinstance(category_value, str):
            raise CapitalTableError(
                "row_not_recognized", f"Expected a text category at {locator}"
            )
        category = category_value
    return _build_row(name_cells[0][1], values, category, locator, seen_codes)


def parse_capital_bulletin(content: bytes, filename: str) -> CapitalTable:
    """Parse one bulletin sheet Art_121 from cell values and its header order."""
    digest = sha256(content).hexdigest()
    try:
        workbook = openpyxl.load_workbook(
            io.BytesIO(content), read_only=True, data_only=True
        )
    except Exception as error:
        raise CapitalTableError(
            "file_corrupt", f"{filename}: workbook could not be opened: {error}"
        ) from error
    try:
        if "Art_121" not in workbook.sheetnames:
            raise CapitalTableError(
                "sheet_missing", f"{filename}: sheet Art_121 was not found"
            )
        sheet = workbook["Art_121"]
        covered: str | None = None
        header: _BulletinHeader | None = None
        header_row = 0
        rows: list[CapitalRow] = []
        seen_codes: set[str] = set()
        for row_index, raw_row in enumerate(sheet.iter_rows(values_only=True), start=1):
            cells = list(raw_row)
            if covered is None:
                for cell in cells:
                    if isinstance(cell, str) and _CIFRAS_RE.search(cell) is not None:
                        parsed = _period_from_text(cell)
                        if parsed is None:
                            raise CapitalTableError(
                                "period_mismatch",
                                f"{filename}: covered period text was not recognized",
                            )
                        covered = parsed
                        break
            if header is None:
                key_matches = _pull_header_keys(cells)
                if key_matches:
                    if len(key_matches) != 3 or len({key for _, key in key_matches}) != 3:
                        raise CapitalTableError(
                            "header_not_recognized",
                            f"{filename}: row {row_index} is not a valid "
                            "CCF/CCB/ICAP header",
                        )
                    key_by_column = {column: key for column, key in key_matches}
                    header = _BulletinHeader(
                        key_by_column=MappingProxyType(key_by_column),
                        min_column=min(key_by_column),
                        max_column=max(key_by_column),
                    )
                    header_row = row_index
                elif _is_bulletin_header_like(cells):
                    raise CapitalTableError(
                        "header_not_recognized",
                        f"{filename}: row {row_index} does not name CCF, CCB, and "
                        "ICAP columns",
                    )
                continue
            if row_index <= header_row:
                continue
            if not any(not _is_empty_cell(cell) for cell in cells):
                break
            first_value = next(cell for cell in cells if not _is_empty_cell(cell))
            if isinstance(first_value, str) and _FOOTER_MARK_RE.match(
                first_value.strip()
            ):
                break
            row = _parse_bulletin_row(cells, header, row_index, seen_codes)
            rows.append(row)
            if row.source_label == "Total Banca Múltiple":
                break
        if header is None:
            raise CapitalTableError(
                "header_not_recognized",
                f"{filename}: CCF, CCB, and ICAP column header was not recognized",
            )
        if covered is None:
            raise CapitalTableError(
                "period_mismatch", f"{filename}: covered period text was not found"
            )
        if not rows:
            raise CapitalTableError("empty", f"{filename}: table has no bank rows")
        _require_total(rows, filename)
        expected = _period_from_filename(filename)
        # A bulletin holds the capital of its own month or of the month before.
        lag = _month_index(expected) - _month_index(covered)
        if lag not in (0, 1):
            raise CapitalTableError(
                "period_mismatch",
                f"{filename}: covered period {covered} does not fit filename month {expected}",
            )
        return CapitalTable(
            period=covered,
            kind="bulletin",
            filename=filename,
            sha256=digest,
            rows=tuple(rows),
        )
    finally:
        workbook.close()


def _table_key(row: CapitalRow) -> str:
    return _TOTAL_CODE if row.institution_code is None else row.institution_code


def _reconstruct_row(
    kept: CapitalRow,
    observations: tuple[CapitalObservation, ...],
    kept_sha256: str,
) -> CapitalReconciledRow:
    return CapitalReconciledRow(
        source_label=kept.source_label,
        institution_code=kept.institution_code,
        ccf=kept.ccf,
        ccb=kept.ccb,
        icap=kept.icap,
        category=kept.category,
        locator=kept.locator,
        sha256=kept_sha256,
        observations=observations,
    )


def _observe_row(row: CapitalRow, table: CapitalTable) -> CapitalReconciledRow:
    observation = CapitalObservation(
        filename=table.filename,
        sha256=table.sha256,
        locator=row.locator,
        kind=table.kind,
    )
    return _reconstruct_row(row, (observation,), table.sha256)


def _row_map(table: CapitalTable) -> dict[str, CapitalRow]:
    return {_table_key(row): row for row in table.rows}


def _compare_tables(reference: CapitalTable, candidate: CapitalTable) -> list[str]:
    differences: list[str] = []
    reference_rows = _row_map(reference)
    candidate_rows = _row_map(candidate)
    missing = sorted(set(reference_rows) - set(candidate_rows))
    extra = sorted(set(candidate_rows) - set(reference_rows))
    for code in missing:
        differences.append(f"{candidate.filename}: missing bank {code}")
    for code in extra:
        differences.append(f"{candidate.filename}: extra bank {code}")
    for code in sorted(set(reference_rows) & set(candidate_rows)):
        base = reference_rows[code]
        other = candidate_rows[code]
        for field_name, left, right in (
            ("CCF", base.ccf, other.ccf),
            ("CCB", base.ccb, other.ccb),
            ("ICAP", base.icap, other.icap),
        ):
            if abs(right - left) > _TOLERANCE:
                differences.append(
                    f"{candidate.filename}: bank {code} {field_name} differs "
                    f"({left} vs {right})"
                )
        if base.category != other.category:
            differences.append(
                f"{candidate.filename}: bank {code} category differs "
                f"({base.category!r} vs {other.category!r})"
            )
    return differences


def _single_file_month(table: CapitalTable) -> CapitalMonth:
    rows = tuple(_observe_row(row, table) for row in table.rows)
    return CapitalMonth(
        period=table.period,
        status="single_file",
        files=(table.filename,),
        rows=rows,
    )


def _reconcile_period(period: str, tables: list[CapitalTable]) -> CapitalMonth:
    ordered_tables = sorted(tables, key=lambda table: table.filename)
    files = tuple(table.filename for table in ordered_tables)
    if len(ordered_tables) == 1:
        return _single_file_month(ordered_tables[0])
    pdfs = [table for table in ordered_tables if table.kind == "pdf"]
    bulletins = [table for table in ordered_tables if table.kind == "bulletin"]
    differences: list[str] = []
    if len(pdfs) != 1 or not bulletins:
        if len(pdfs) == 0:
            differences.append("no readable PDF table is present")
            if len(bulletins) > 1:
                reference = bulletins[0]
                for candidate in bulletins[1:]:
                    differences.extend(_compare_tables(reference, candidate))
        elif len(pdfs) > 1:
            differences.append("more than one PDF table is present")
        else:
            differences.append("no bulletin table is present")
        return CapitalMonth(
            period=period,
            status="conflict",
            files=files,
            rows=(),
            differences=tuple(differences),
        )
    pdf = pdfs[0]
    for bulletin in bulletins:
        differences.extend(_compare_tables(pdf, bulletin))
    if differences:
        return CapitalMonth(
            period=period,
            status="conflict",
            files=files,
            rows=(),
            differences=tuple(differences),
        )
    kept_table = bulletins[0]
    observations_by_key: dict[str, list[CapitalObservation]] = {}
    for table in ordered_tables:
        for row in table.rows:
            key = _table_key(row)
            observations_by_key.setdefault(key, []).append(
                CapitalObservation(
                    filename=table.filename,
                    sha256=table.sha256,
                    locator=row.locator,
                    kind=table.kind,
                )
            )
    reconciled: list[CapitalReconciledRow] = []
    for kept_row in kept_table.rows:
        key = _table_key(kept_row)
        observations = tuple(observations_by_key[key])
        reconciled.append(
            _reconstruct_row(kept_row, observations, kept_table.sha256)
        )
    return CapitalMonth(
        period=period,
        status="verified_two_files",
        files=files,
        rows=tuple(reconciled),
    )


def _isolate_disputed(period: str, tables: list[CapitalTable], limit: int) -> CapitalMonth | None:
    """Reconcile the month without the few banks that the files print with different numbers."""
    by_table = [_row_map(table) for table in tables]
    if any(set(rows) != set(by_table[0]) for rows in by_table[1:]):
        return None
    pdf = next(table for table in tables if table.kind == "pdf")
    disputed: set[str] = set()
    for key, base in _row_map(pdf).items():
        for rows in by_table:
            other = rows[key]
            pairs = ((base.ccf, other.ccf), (base.ccb, other.ccb), (base.icap, other.icap))
            if base.category != other.category or any(abs(b - a) > _TOLERANCE for a, b in pairs):
                disputed.add(key)
    if len(disputed - {_TOTAL_CODE}) > limit:
        return None
    kept = [
        replace(table, rows=tuple(row for row in table.rows if _table_key(row) not in disputed))
        for table in tables
    ]
    month = _reconcile_period(period, kept)
    if month.status != "verified_two_files":
        return None
    disputed_rows = tuple(
        _reconstruct_row(
            row,
            tuple(
                CapitalObservation(table.filename, table.sha256, found[key].locator, table.kind)
                for table, found in zip(tables, by_table, strict=True)
            ),
            pdf.sha256,
        )
        for key, row in _row_map(pdf).items()
        if key in disputed
    )
    return replace(month, disputed=disputed_rows)


def isolate_capital_conflicts(
    tables: Iterable[CapitalTable], months: Iterable[CapitalMonth], *, max_banks: int
) -> tuple[CapitalMonth, ...]:
    """Replace a conflict month when one PDF and its bulletins disagree on at most max_banks."""
    grouped: dict[str, list[CapitalTable]] = {}
    for table in tables:
        grouped.setdefault(table.period, []).append(table)
    result: list[CapitalMonth] = []
    for month in months:
        found = sorted(grouped.get(month.period, []), key=lambda table: table.filename)
        kinds = [table.kind for table in found]
        isolated = None
        if month.status == "conflict" and kinds.count("pdf") == 1 and "bulletin" in kinds:
            isolated = _isolate_disputed(month.period, found, max_banks)
        result.append(
            month if isolated is None else replace(isolated, differences=month.differences)
        )
    return tuple(result)


def reconcile_capital(tables: Iterable[CapitalTable]) -> tuple[CapitalMonth, ...]:
    """Reconcile readable tables by month, keeping only verified values."""
    grouped: dict[str, list[CapitalTable]] = {}
    for table in tables:
        grouped.setdefault(table.period, []).append(table)
    return tuple(
        _reconcile_period(period, grouped[period]) for period in sorted(grouped)
    )
