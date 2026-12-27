"""Strict readers for official CNBV SOFIPO series and capitalization files.

The historical workbook is read from its pivot cache without loading worksheet
XML. The monthly capitalization PDFs are read column by column from the table's
ruling lines, so separated characters stay inside their own column. Values are
kept only after the accounting identity or the row check passes.
"""

from __future__ import annotations

import bisect
import csv
import io
import math
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal, localcontext
from hashlib import sha256
from pathlib import Path
from typing import IO, Any, Final, NoReturn

import pdfplumber

from mx_bank_monitor.ingestion.discovery import is_audit_error_code, sanitize_summary

_ERROR_FILE_NOT_RECOGNIZED: Final = "file_not_recognized"
_ERROR_PERIOD_MISMATCH: Final = "period_mismatch"
_ERROR_TABLE_NOT_READABLE: Final = "table_not_readable"
_ERROR_EMPTY: Final = "empty"

_MAX_WORKBOOK_MEMBER_BYTES: Final = 200 * 1024 * 1024
_MAX_CATALOG_BYTES: Final = 16 * 1024 * 1024
_MAX_PDF_BYTES: Final = 64 * 1024 * 1024
_PIVOT_DEFINITION_MEMBER: Final = "xl/pivotCache/pivotCacheDefinition1.xml"
_PIVOT_RECORDS_MEMBER: Final = "xl/pivotCache/pivotCacheRecords1.xml"
_WORKBOOK_MEMBER: Final = "xl/workbook.xml"
_WORKBOOK_RELS_MEMBER: Final = "xl/_rels/workbook.xml.rels"
_FALLBACK_CAT_MEMBER: Final = "xl/worksheets/sheet1.xml"
_COMPANY_CODE_RE: Final = re.compile(r"027\d{3}\Z")
_NON_COMPANY_CODE: Final = "027999"
_PERIOD_RE: Final = re.compile(r"(?:19|20)\d{4}\Z")
_CAPITAL_FILENAME_RE: Final = re.compile(r"ICAP_SOFIPOS_(\d{6})\.pdf\Z")
_EXCEL_NUMBER_RE: Final = re.compile(r"-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][-+]?\d+)?\Z")
_AMOUNT_RE: Final = re.compile(r"-?[\d,]+(?:\.\d+)?\Z")
_PERCENT_RE: Final = re.compile(r"-?[\d,]+(?:\.\d+)?\Z")
_MARKERS: Final = frozenset({"", "-", "n.d.", "n.a.", "n.c."})
_MONTH_NUMBERS: Final = {
    "enero": "01",
    "febrero": "02",
    "marzo": "03",
    "abril": "04",
    "mayo": "05",
    "junio": "06",
    "julio": "07",
    "agosto": "08",
    "septiembre": "09",
    "octubre": "10",
    "noviembre": "11",
    "diciembre": "12",
}
_CIFRAS_COMPACT_RE: Final = re.compile(
    r"(?i)cifrasal\d{1,2}de([a-z]+?)de((?:19|20)\d{2})"
)
_XML_FORBIDDEN: Final = (b"<!doctype", b"<!entity")

TARGET_CONCEPTS: Final[dict[str, str]] = {
    "100000000000": "total_assets",
    "200000000000": "liabilities",
    "400000000000": "equity_accounts",
    "2700420": "net_income_ytd",
    "130000000000": "performing_loans",
    "135000000000": "past_due_loans",
    "139000000000": "loan_loss_reserves",
    "210000000000": "traditional_deposits",
}
_CONCEPT_ORDER: Final = tuple(TARGET_CONCEPTS.values())
_IDENTITY_CONCEPTS: Final = (
    "total_assets",
    "liabilities",
    "equity_accounts",
    "net_income_ytd",
)


class SofipoSourceError(Exception):
    """Stable source error for an unreadable or mismatched SOFIPO file."""

    def __init__(self, code: str, summary: str) -> None:
        if not is_audit_error_code(code):
            raise ValueError("SOFIPO error code is not audit-compatible")
        self.code = code
        self.safe_summary = sanitize_summary(summary)
        super().__init__(self.safe_summary)


def _fail(code: str, summary: str) -> NoReturn:
    raise SofipoSourceError(code, summary)


@dataclass(frozen=True, slots=True)
class SofipoCheckFailure:
    code: str
    reason: str
    locator: int | None = None
    period: str | None = None
    company_code: str | None = None
    concept: str | None = None


@dataclass(frozen=True, slots=True)
class SofipoCompany:
    code: str
    name: str


@dataclass(frozen=True, slots=True)
class SofipoSeriesValue:
    period: str
    company_code: str
    company_name: str
    concept: str
    value: Decimal
    locator: int


@dataclass(frozen=True, slots=True)
class SofipoSeriesResult:
    values: tuple[SofipoSeriesValue, ...]
    companies: tuple[SofipoCompany, ...]
    failed_checks: tuple[SofipoCheckFailure, ...]
    record_count: int
    source_file: str = ""
    source_sha256: str = ""


@dataclass(frozen=True, slots=True)
class SofipoCapitalRow:
    code: str
    printed_name: str
    net_capital: Decimal | None
    requirement: Decimal | None
    nicap_percent: Decimal | None
    category: str | None
    status: str
    reason: str | None
    locator: int


@dataclass(frozen=True, slots=True)
class SofipoTotalCheck:
    printed_net_capital: Decimal | None
    printed_requirement: Decimal | None
    summed_net_capital: Decimal
    summed_requirement: Decimal
    net_capital_difference: Decimal | None
    requirement_difference: Decimal | None
    tolerance: Decimal
    passed: bool | None


@dataclass(frozen=True, slots=True)
class SofipoCapitalResult:
    period: str
    rows: tuple[SofipoCapitalRow, ...]
    total_check: SofipoTotalCheck
    failed_checks: tuple[SofipoCheckFailure, ...]
    source_file: str = ""
    source_sha256: str = ""


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _is_valid_company_code(code: object) -> bool:
    return type(code) is str and _COMPANY_CODE_RE.fullmatch(code) is not None


def _is_company(code: str) -> bool:
    return _is_valid_company_code(code) and code != _NON_COMPANY_CODE


class _GuardedReader:
    """Read bytes from a ZIP member while enforcing size and XML safety."""

    def __init__(self, stream: IO[bytes], limit: int) -> None:
        self._stream = stream
        self._limit = limit
        self._count = 0
        self._tail = b""

    def read(self, size: int = -1) -> bytes:
        data: bytes = self._stream.read(size)
        self._count += len(data)
        if self._count > self._limit:
            _fail(_ERROR_TABLE_NOT_READABLE, "The workbook member exceeds its size limit.")
        if b"\x00" in data:  # UTF-16 or UTF-32 would hide a forbidden declaration.
            _fail(_ERROR_TABLE_NOT_READABLE, "The workbook XML is not UTF-8.")
        lowered = (self._tail + data).lower()
        if any(marker in lowered for marker in _XML_FORBIDDEN):
            _fail(_ERROR_TABLE_NOT_READABLE, "The workbook XML contains a forbidden declaration.")
        self._tail = lowered[-16:]
        return data

    def close(self) -> None:
        self._stream.close()


def _workbook_infos(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    return {info.filename: info for info in archive.infolist()}


def _require_member(
    infos: dict[str, zipfile.ZipInfo],
    name: str,
    *,
    limit: int,
    recognized: bool = True,
) -> zipfile.ZipInfo:
    info = infos.get(name)
    if info is None:
        code = _ERROR_FILE_NOT_RECOGNIZED if recognized else _ERROR_TABLE_NOT_READABLE
        _fail(code, f"The workbook member {name} is missing.")
    if info.flag_bits & 0x1:
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The workbook member is encrypted.")
    if info.file_size > limit:
        _fail(_ERROR_TABLE_NOT_READABLE, f"The workbook member {name} exceeds its size limit.")
    return info


def _read_member_bytes(archive: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    if info.file_size > limit:
        _fail(_ERROR_TABLE_NOT_READABLE, f"The workbook member {info.filename} is too large.")
    try:
        with archive.open(info) as raw:
            reader = _GuardedReader(raw, limit)
            try:
                chunks: list[bytes] = []
                while True:
                    chunk = reader.read(65536)
                    if not chunk:
                        break
                    chunks.append(chunk)
                return b"".join(chunks)
            finally:
                reader.close()
    except zipfile.BadZipFile:
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The workbook ZIP member could not be read.")
    except OSError:
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The workbook ZIP member could not be read.")


def _parse_xml_bytes(data: bytes, label: str) -> ET.Element:
    try:
        return ET.fromstring(data)
    except ET.ParseError:
        _fail(_ERROR_TABLE_NOT_READABLE, f"The {label} XML is not well formed.")


def _resolve_cat_member(
    archive: zipfile.ZipFile,
    infos: dict[str, zipfile.ZipInfo],
) -> str:
    if _WORKBOOK_MEMBER in infos and _WORKBOOK_RELS_MEMBER in infos:
        workbook_info = _require_member(
            infos, _WORKBOOK_MEMBER, limit=_MAX_CATALOG_BYTES
        )
        rels_info = _require_member(infos, _WORKBOOK_RELS_MEMBER, limit=_MAX_CATALOG_BYTES)
        workbook_root = _parse_xml_bytes(
            _read_member_bytes(archive, workbook_info, _MAX_CATALOG_BYTES), "workbook"
        )
        rels_root = _parse_xml_bytes(
            _read_member_bytes(archive, rels_info, _MAX_CATALOG_BYTES), "workbook relationships"
        )
        relationship_id: str | None = None
        for element in workbook_root.iter():
            if _local_name(element.tag) != "sheet":
                continue
            if element.get("name") != "Cat":
                continue
            for key, value in element.attrib.items():
                if _local_name(key) == "id":
                    relationship_id = value
                    break
            break
        if relationship_id is None:
            _fail(_ERROR_FILE_NOT_RECOGNIZED, "The workbook does not contain the Cat sheet.")
        target: str | None = None
        for element in rels_root.iter():
            if _local_name(element.tag) != "Relationship":
                continue
            if element.get("Id") == relationship_id:
                target = element.get("Target")
                break
        if not target:
            _fail(_ERROR_FILE_NOT_RECOGNIZED, "The Cat sheet relationship is missing.")
        member_name = target.lstrip("/") if target.startswith("/") else f"xl/{target}"
        parts: list[str] = []
        for part in member_name.replace("\\", "/").split("/"):
            if part in ("", "."):
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        resolved = "/".join(parts)
        if resolved not in infos:
            _fail(_ERROR_FILE_NOT_RECOGNIZED, "The Cat worksheet member is missing.")
        return resolved
    if _FALLBACK_CAT_MEMBER in infos:
        return _FALLBACK_CAT_MEMBER
    _fail(_ERROR_FILE_NOT_RECOGNIZED, "The workbook does not contain a Cat sheet.")


def _shared_strings(
    archive: zipfile.ZipFile, infos: dict[str, zipfile.ZipInfo]
) -> list[str]:
    name = "xl/sharedStrings.xml"
    if name not in infos:
        return []
    info = _require_member(infos, name, limit=_MAX_CATALOG_BYTES)
    root = _parse_xml_bytes(
        _read_member_bytes(archive, info, _MAX_CATALOG_BYTES), "shared strings"
    )
    strings: list[str] = []
    for element in root:
        if _local_name(element.tag) != "si":
            continue
        text_parts = [
            node.text or ""
            for node in element.iter()
            if _local_name(node.tag) == "t"
        ]
        strings.append("".join(text_parts))
    return strings


def _column_index(reference: str) -> int:
    index = 0
    found = False
    for char in reference:
        if "A" <= char <= "Z":
            found = True
            index = index * 26 + (ord(char) - ord("A") + 1)
        elif "a" <= char <= "z":
            found = True
            index = index * 26 + (ord(char) - ord("a") + 1)
        else:
            break
    if not found:
        _fail(_ERROR_TABLE_NOT_READABLE, "A Cat worksheet cell has no column reference.")
    return index


def _cell_value(cell: ET.Element, shared: list[str]) -> str:
    cell_type = cell.get("t")
    raw_value: str | None = None
    inline_parts: list[str] = []
    for node in cell.iter():
        tag = _local_name(node.tag)
        if tag == "v":
            raw_value = node.text or ""
        elif tag == "t":
            inline_parts.append(node.text or "")
    if cell_type == "s":
        if raw_value is None:
            return ""
        try:
            index = int(raw_value)
            return shared[index]
        except (ValueError, IndexError):
            _fail(_ERROR_TABLE_NOT_READABLE, "A Cat shared string reference is invalid.")
    if cell_type == "inlineStr":
        return "".join(inline_parts)
    return raw_value or ""


def _read_cat_rows(
    data: bytes, shared: list[str]
) -> list[dict[int, str]]:
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        _fail(_ERROR_TABLE_NOT_READABLE, "The Cat worksheet XML is not well formed.")
    rows: list[dict[int, str]] = []
    for row in root.iter():
        if _local_name(row.tag) != "row":
            continue
        cells: dict[int, str] = {}
        for cell in row:
            if _local_name(cell.tag) != "c":
                continue
            reference = cell.get("r")
            if reference is None:
                continue
            cells[_column_index(reference)] = _cell_value(cell, shared)
        if cells:
            rows.append(cells)
    return rows


def _read_companies(archive: zipfile.ZipFile, infos: dict[str, zipfile.ZipInfo]) -> tuple[
    dict[str, str], list[SofipoCompany]
]:
    cat_member = _resolve_cat_member(archive, infos)
    info = _require_member(infos, cat_member, limit=_MAX_CATALOG_BYTES)
    shared = _shared_strings(archive, infos)
    rows = _read_cat_rows(
        _read_member_bytes(archive, info, _MAX_CATALOG_BYTES), shared
    )
    header_index: int | None = None
    clave_column: int | None = None
    name_column: int | None = None
    for position, row in enumerate(rows):
        for column, value in row.items():
            normalized = " ".join(value.split()).lower()
            if "clave casfim" in normalized:
                clave_column = column
            if normalized == "nombre" or normalized.startswith("nombre "):
                name_column = column
        if clave_column is not None and name_column is not None:
            header_index = position
            break
    if header_index is None or clave_column is None or name_column is None:
        _fail(_ERROR_TABLE_NOT_READABLE, "The Cat worksheet header could not be found.")
    body = rows[header_index + 1 :]
    candidates: list[int] = []
    for row in body:
        for column in row:
            if column in (clave_column, name_column):
                continue
            if column not in candidates:
                candidates.append(column)
    code_column: int | None = None
    best_score = 0
    for column in candidates:
        score = sum(
            1
            for row in body
            if _is_company(row.get(column, "").strip())
        )
        if score > best_score:
            best_score = score
            code_column = column
    if code_column is None:
        for column in sorted(candidates):
            if column > max(clave_column, name_column):
                code_column = column
                break
    if code_column is None:
        _fail(_ERROR_TABLE_NOT_READABLE, "The Cat company-code column could not be found.")
    names: dict[str, str] = {}
    for row in body:
        raw_code = row.get(code_column)
        if raw_code is None:
            continue
        code = raw_code.strip()
        if not _is_company(code):
            continue
        name = " ".join(row.get(name_column, "").split())
        if not name:
            continue
        if code in names and names[code] != name:
            _fail(_ERROR_TABLE_NOT_READABLE, "The Cat worksheet repeats a company code.")
        names[code] = name
    companies = tuple(SofipoCompany(code, names[code]) for code in sorted(names))
    return names, list(companies)


def _parse_definition_fields(data: bytes) -> tuple[list[list[str]], dict[str, int]]:
    root = _parse_xml_bytes(data, "pivot cache definition")
    fields: list[tuple[str, list[str]]] = []
    for element in root.iter():
        if _local_name(element.tag) != "cacheField":
            continue
        name = element.get("name")
        if name is None:
            _fail(_ERROR_TABLE_NOT_READABLE, "A pivot cache field has no name.")
        shared_items: list[str] = []
        for child in element:
            if _local_name(child.tag) != "sharedItems":
                continue
            for item in child:
                tag = _local_name(item.tag)
                if tag not in ("n", "s"):
                    # Records point to an item by its position, so none may be left out.
                    _fail(_ERROR_TABLE_NOT_READABLE, "A pivot cache shared item is not a value.")
                value = item.get("v")
                if value is None:
                    _fail(_ERROR_TABLE_NOT_READABLE, "A pivot cache shared item has no value.")
                shared_items.append(value)
            declared_count = child.get("count")
            if declared_count is not None and declared_count != str(len(shared_items)):
                _fail(_ERROR_TABLE_NOT_READABLE, "The pivot cache shared items are incomplete.")
        fields.append((name, shared_items))
    names = [name for name, _ in fields]
    expected = ["cve_concepto", "cve_periodo", "cve_institucion", "valor"]
    if names != expected:
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The pivot cache fields do not match the source.")
    return [items for _name, items in fields], {name: index for index, name in enumerate(names)}


def _resolve_dimension(item: ET.Element, shared: list[str]) -> str:
    tag = _local_name(item.tag)
    if tag == "x":
        raw = item.get("v")
        if raw is None:
            _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record index has no value.")
        try:
            index = int(raw)
            return shared[index]
        except (ValueError, IndexError):
            _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record index is out of range.")
    if tag in ("n", "s"):
        raw = item.get("v")
        if raw is not None:
            return raw
    _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record dimension is invalid.")


def _parse_excel_number(text: str) -> Decimal:
    if _EXCEL_NUMBER_RE.fullmatch(text) is None:
        _fail(_ERROR_TABLE_NOT_READABLE, "A pivot cache number is invalid.")
    # Excel writes the binary number (589784736.71000004). Its shortest form is the amount that was
    # typed. No calculation uses a float.
    try:
        number = float(text)
    except ValueError:
        _fail(_ERROR_TABLE_NOT_READABLE, "A pivot cache number is invalid.")
    if not math.isfinite(number):
        _fail(_ERROR_TABLE_NOT_READABLE, "A pivot cache number is not finite.")
    value = Decimal(repr(number))
    if value.is_zero():
        return value.copy_abs()
    return value


def _resolve_value(item: ET.Element, shared: list[str]) -> Decimal | None:
    tag = _local_name(item.tag)
    if tag == "m":
        return None
    if tag == "n":
        raw = item.get("v")
        if raw is None:
            _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record number has no value.")
        return _parse_excel_number(raw)
    if tag == "x":
        raw = item.get("v")
        if raw is None:
            _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record value index has no value.")
        try:
            index = int(raw)
            text = shared[index]
        except (ValueError, IndexError):
            _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record value index is out of range.")
        return _parse_excel_number(text)
    _fail(_ERROR_TABLE_NOT_READABLE, "A pivot record value is invalid.")


def _valid_first_period(first_period: str) -> str:
    if _PERIOD_RE.fullmatch(first_period) is None:
        raise ValueError("first_period must use YYYYMM format")
    month = int(first_period[4:])
    if month < 1 or month > 12:
        raise ValueError("first_period must use a valid month")
    return first_period


def parse_sofipo_series(
    content: bytes,
    filename: str,
    *,
    first_period: str = "202201",
) -> SofipoSeriesResult:
    """Read verified company-month observations from the CNBV SOFIPO workbook."""
    if type(content) is not bytes:
        raise TypeError("content must be bytes")
    if type(filename) is not str:
        raise TypeError("filename must be str")
    first = _valid_first_period(first_period)
    if not content:
        _fail(_ERROR_EMPTY, "The workbook file is empty.")
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except (zipfile.BadZipFile, zipfile.LargeZipFile, OSError):
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The workbook file is not a readable XLSM archive.")
    with archive:
        infos = _workbook_infos(archive)
        definition_info = _require_member(
            infos, _PIVOT_DEFINITION_MEMBER, limit=_MAX_WORKBOOK_MEMBER_BYTES
        )
        records_info = _require_member(
            infos, _PIVOT_RECORDS_MEMBER, limit=_MAX_WORKBOOK_MEMBER_BYTES
        )
        names, companies = _read_companies(archive, infos)
        definition_data = _read_member_bytes(
            archive, definition_info, _MAX_WORKBOOK_MEMBER_BYTES
        )
        shared_lists, field_index = _parse_definition_fields(definition_data)
        concept_index = field_index["cve_concepto"]
        period_index = field_index["cve_periodo"]
        institution_index = field_index["cve_institucion"]
        value_index = field_index["valor"]
        seen: dict[tuple[str, str, str], tuple[int, Decimal | None]] = {}
        conflicts: set[tuple[str, str, str]] = set()
        failures: list[SofipoCheckFailure] = []
        reported_conflicts: set[tuple[str, str, str]] = set()
        reported_unknown: set[str] = set()
        reported_blanks: set[tuple[str, str, str]] = set()
        record_count = 0
        expected_count: int | None = None
        try:
            with archive.open(records_info) as raw:
                guard = _GuardedReader(raw, _MAX_WORKBOOK_MEMBER_BYTES)
                try:
                    parser = ET.iterparse(guard, events=("start", "end"))
                    root: ET.Element | None = None
                    for event, element in parser:
                        if event == "start":
                            if root is None:
                                root = element
                                if _local_name(element.tag) != "pivotCacheRecords":
                                    _fail(
                                        _ERROR_FILE_NOT_RECOGNIZED,
                                        "The pivot cache records root is not recognized.",
                                    )
                                count_raw = element.get("count")
                                if count_raw is not None:
                                    try:
                                        expected_count = int(count_raw)
                                    except ValueError:
                                        _fail(
                                            _ERROR_TABLE_NOT_READABLE,
                                            "The pivot cache record count is invalid.",
                                        )
                            continue
                        if _local_name(element.tag) != "r":
                            continue
                        record_count += 1
                        locator = record_count
                        children = list(element)
                        if len(children) != 4:
                            _fail(
                                _ERROR_TABLE_NOT_READABLE,
                                f"Pivot record {locator} does not have four fields.",
                            )
                        concept_code = _resolve_dimension(
                            children[concept_index], shared_lists[concept_index]
                        )
                        concept = TARGET_CONCEPTS.get(concept_code)
                        if concept is not None:
                            period = _resolve_dimension(
                                children[period_index], shared_lists[period_index]
                            )
                            if _PERIOD_RE.fullmatch(period) is None:
                                _fail(
                                    _ERROR_TABLE_NOT_READABLE,
                                    f"Pivot record {locator} has an invalid period.",
                                )
                            institution = _resolve_dimension(
                                children[institution_index],
                                shared_lists[institution_index],
                            )
                            if _is_company(institution) and period >= first:
                                value = _resolve_value(
                                    children[value_index], shared_lists[value_index]
                                )
                                if institution not in names:
                                    if institution not in reported_unknown:
                                        reported_unknown.add(institution)
                                        failures.append(
                                            SofipoCheckFailure(
                                                code="unknown_company_code",
                                                reason="company code is absent from Cat",
                                                locator=locator,
                                                period=period,
                                                company_code=institution,
                                                concept=concept,
                                            )
                                        )
                                else:
                                    key = (period, institution, concept)
                                    if key in conflicts:
                                        pass
                                    elif key in seen:
                                        first_locator, first_value = seen[key]
                                        if first_value != value:
                                            conflicts.add(key)
                                            if key not in reported_conflicts:
                                                reported_conflicts.add(key)
                                                failures.append(
                                                    SofipoCheckFailure(
                                                        code="duplicate_key_conflict",
                                                        reason=(
                                                            f"records {first_locator} and "
                                                            f"{locator} disagree"
                                                        ),
                                                        locator=locator,
                                                        period=period,
                                                        company_code=institution,
                                                        concept=concept,
                                                    )
                                                )
                                    else:
                                        seen[key] = (locator, value)
                                        if value is None and key not in reported_blanks:
                                            reported_blanks.add(key)
                                            failures.append(
                                                SofipoCheckFailure(
                                                    code="blank_value",
                                                    reason="the source cell is blank",
                                                    locator=locator,
                                                    period=period,
                                                    company_code=institution,
                                                    concept=concept,
                                                )
                                            )
                        element.clear()
                        if root is not None:
                            root.clear()
                finally:
                    guard.close()
        except SofipoSourceError:
            raise
        except (ET.ParseError, zipfile.BadZipFile, OSError):
            _fail(_ERROR_TABLE_NOT_READABLE, "The pivot cache records could not be read.")
        if expected_count is not None and expected_count != record_count:
            _fail(
                _ERROR_TABLE_NOT_READABLE,
                "The pivot cache record count does not match its records.",
            )
        if record_count == 0:
            _fail(_ERROR_EMPTY, "The workbook pivot cache contains no records.")
        by_month: dict[tuple[str, str], dict[str, tuple[Decimal, int]]] = {}
        for (period, company_code, concept), (_locator, value) in seen.items():
            if value is None or (period, company_code, concept) in conflicts:
                continue
            by_month.setdefault((period, company_code), {})[concept] = (
                value,
                _locator,
            )
        # Months with only conflicts or blanks still need an identity decision.
        for period, company_code, _concept in seen:
            if not _is_company(company_code) or period < first:
                continue
            by_month.setdefault((period, company_code), {})
        values: list[SofipoSeriesValue] = []
        for period, company_code in sorted(by_month):
            month_values = by_month[(period, company_code)]
            missing = [
                concept
                for concept in _IDENTITY_CONCEPTS
                if concept not in month_values
            ]
            if missing:
                failures.append(
                    SofipoCheckFailure(
                        code="accounting_identity_incomplete",
                        reason=f"missing:{','.join(missing)}",
                        period=period,
                        company_code=company_code,
                    )
                )
                continue
            assets = month_values["total_assets"][0]
            liabilities = month_values["liabilities"][0]
            equity = month_values["equity_accounts"][0]
            result = month_values["net_income_ytd"][0]
            difference = assets - liabilities - equity - result
            if abs(difference) > Decimal(1):
                failures.append(
                    SofipoCheckFailure(
                        code="accounting_identity_failed",
                        reason=f"difference={difference}",
                        locator=month_values["total_assets"][1],
                        period=period,
                        company_code=company_code,
                        concept="total_assets",
                    )
                )
                continue
            company_name = names[company_code]
            for concept in _CONCEPT_ORDER:
                found = month_values.get(concept)
                if found is None:
                    continue
                value, locator = found
                values.append(
                    SofipoSeriesValue(
                        period=period,
                        company_code=company_code,
                        company_name=company_name,
                        concept=concept,
                        value=value,
                        locator=locator,
                    )
                )
        return SofipoSeriesResult(
            values=tuple(values),
            companies=tuple(companies),
            failed_checks=tuple(failures),
            record_count=record_count,
            source_file=filename,
            source_sha256=sha256(content).hexdigest(),
        )


# PDF reading helpers.


def _normalize_text(text: str) -> str:
    return " ".join(text.split())


def _strip_all(text: str) -> str:
    return "".join(text.split())


def _pdf_column_bounds(page: Any) -> list[float]:
    xs: list[float] = []
    for line in page.lines:
        x0 = float(line["x0"])
        x1 = float(line["x1"])
        if abs(x1 - x0) < 0.5:
            xs.append(x0)
    for rect in page.rects:
        if float(rect["width"]) < 0.5:
            xs.append(float(rect["x0"]))
    xs.sort()
    bounds: list[float] = []
    for x in xs:
        if not bounds or x - bounds[-1] > 3.0:
            bounds.append(x)
    if len(bounds) - 1 in (6, 7, 8):
        return bounds
    fallback = _pdf_bounds_from_segments(page)
    return fallback if fallback is not None else bounds


def _line_segments(page: Any) -> list[list[tuple[float, float, str]]]:
    chars = sorted(page.chars, key=lambda c: (float(c["top"]) + float(c["bottom"])) / 2.0)
    groups: list[list[Any]] = []
    last_mid: float | None = None
    for char in chars:
        if not str(char["text"]).strip():
            continue
        mid = (float(char["top"]) + float(char["bottom"])) / 2.0
        if groups and last_mid is not None and mid - last_mid <= 4.0:
            groups[-1].append(char)
        else:
            groups.append([char])
        last_mid = mid
    result: list[list[tuple[float, float, str]]] = []
    for group in groups:
        segments: list[tuple[float, float, list[Any]]] = []
        for char in sorted(group, key=lambda item: float(item["x0"])):
            x0 = float(char["x0"])
            x1 = float(char["x1"])
            if segments and x0 - segments[-1][1] <= 6.0:
                old_x0, _old_x1, old_chars = segments[-1]
                old_chars.append(char)
                segments[-1] = (old_x0, max(_old_x1, x1), old_chars)
            else:
                segments.append((x0, x1, [char]))
        result.append(
            [
                (
                    x0,
                    x1,
                    "".join(str(item["text"]) for item in segment_chars),
                )
                for x0, x1, segment_chars in segments
            ]
        )
    return result


def _pdf_bounds_from_segments(page: Any) -> list[float] | None:
    candidates: list[list[tuple[float, float, str]]] = []
    for line in _line_segments(page):
        if len(line) not in (6, 7, 8):
            continue
        if not any(_is_company(_strip_all(segment[2])) for segment in line):
            continue
        candidates.append(line)
    if not candidates:
        return None
    counts: dict[int, int] = {}
    for line in candidates:
        counts[len(line)] = counts.get(len(line), 0) + 1
    columns = max(counts, key=lambda size: (counts[size], size))
    chosen = [line for line in candidates if len(line) == columns]
    left: list[float] = []
    right: list[float] = []
    for index in range(columns):
        left.append(min(line[index][0] for line in chosen))
        right.append(max(line[index][1] for line in chosen))
    bounds = [left[0] - 2.0]
    for index in range(columns - 1):
        boundary = (right[index] + left[index + 1]) / 2.0
        if boundary <= bounds[-1]:
            return None
        bounds.append(boundary)
    bounds.append(right[-1] + 2.0)
    return bounds


def _pdf_rows(page: Any, bounds: list[float]) -> list[list[str]]:
    columns = len(bounds) - 1
    chars = sorted(page.chars, key=lambda c: (float(c["top"]) + float(c["bottom"])) / 2.0)
    groups: list[list[Any]] = []
    last_mid: float | None = None
    for char in chars:
        mid = (float(char["top"]) + float(char["bottom"])) / 2.0
        if groups and last_mid is not None and mid - last_mid <= 4.0:
            groups[-1].append(char)
        else:
            groups.append([char])
        last_mid = mid
    rows: list[list[str]] = []
    for group in groups:
        cells: list[list[str]] = [[] for _ in range(columns)]
        for char in sorted(group, key=lambda c: float(c["x0"])):
            center = (float(char["x0"]) + float(char["x1"])) / 2.0
            index = bisect.bisect_right(bounds, center) - 1
            if 0 <= index < columns:
                cells[index].append(str(char["text"]))
        rows.append([_normalize_text("".join(cell)) for cell in cells])
    return rows


def _parse_pdf_amount(text: str) -> Decimal | None:
    cleaned = _strip_all(text)
    if cleaned in _MARKERS:
        return None
    if _AMOUNT_RE.fullmatch(cleaned) is None:
        raise ValueError(f"invalid amount: {text!r}")
    return Decimal(cleaned.replace(",", ""))


def _parse_pdf_percent(text: str) -> tuple[Decimal | None, int]:
    cleaned = _strip_all(text)
    if cleaned.endswith("%"):
        cleaned = cleaned[:-1]
    if cleaned in _MARKERS:
        return None, 0
    if _PERCENT_RE.fullmatch(cleaned) is None:
        raise ValueError(f"invalid percent: {text!r}")
    decimals = len(cleaned.split(".", 1)[1]) if "." in cleaned else 0
    return Decimal(cleaned.replace(",", "")), decimals


def _marker_value(text: str) -> str | None:
    cleaned = _strip_all(text).lower()
    if cleaned in _MARKERS:
        return cleaned or "blank"
    return None


def _row_check(
    net_capital: Decimal,
    requirement: Decimal,
    printed_percent: Decimal,
    decimals: int,
) -> bool:
    if requirement <= 0:
        return False
    with localcontext() as context:
        context.prec = 50
        lower_requirement = requirement - Decimal("0.5")
        if lower_requirement <= 0:
            lower_requirement = Decimal("0.0000000001")
        upper_requirement = requirement + Decimal("0.5")
        ratio_a = net_capital / lower_requirement * Decimal(100)
        ratio_b = net_capital / upper_requirement * Decimal(100)
        low = min(ratio_a, ratio_b)
        high = max(ratio_a, ratio_b)
        half_unit = Decimal("0.5") / (Decimal(10) ** decimals)
        return low <= printed_percent + half_unit and high >= printed_percent - half_unit


def _extract_period_from_pdf(page: Any) -> str:
    text = _normalize_text(page.extract_text() or "")
    compact = re.sub(r"\s+", "", text)
    match = _CIFRAS_COMPACT_RE.search(compact)
    if match is None:
        _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization PDF has no Cifras al line.")
    month = _MONTH_NUMBERS.get(match.group(1).lower())
    if month is None:
        _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization PDF has an unknown month.")
    return f"{match.group(2)}{month}"


_COMPANY_CODE_INSIDE_RE: Final = re.compile(r"0270\d{2}")
_NAME_NOTE_RE: Final = re.compile(r"(?:\d+/|\*)+$")


def comparable_company_name(printed_name: str) -> str:
    """Return the name without footnote marks, spaces, accents, or case, to compare two months."""
    decomposed = unicodedata.normalize("NFKD", _strip_all(printed_name).casefold())
    plain = "".join(character for character in decomposed if not unicodedata.combining(character))
    return _NAME_NOTE_RE.sub("", plain)


def _row_code_index(cells: list[str]) -> int | None:
    for index, cell in enumerate(cells):
        cleaned = _strip_all(cell)
        if _is_company(cleaned):
            return index
    return None


def _parse_capital_page(
    page: Any, start_locator: int
) -> tuple[
    list[SofipoCapitalRow],
    Decimal | None,
    Decimal | None,
    Decimal,
    Decimal,
    int,
]:
    bounds = _pdf_column_bounds(page)
    columns = len(bounds) - 1
    if columns not in (6, 7, 8):
        _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization PDF table columns are unreadable.")
    rows = _pdf_rows(page, bounds)
    layout: tuple[int, bool] | None = None
    if columns == 8:
        layout = (1, True)
    elif columns == 6:
        layout = (0, False)
    else:
        for row in rows:
            for index in (0, 1):
                if index < len(row) and _is_company(_strip_all(row[index])):
                    layout = (index, index == 0)
                    break
            if layout is not None:
                break
        if layout is None:
            layout = (0, True)
    code_index, has_category = layout
    name_index = code_index + 1
    capital_index = code_index + 2
    requirement_index = code_index + 3
    percent_index = code_index + 4
    category_index = code_index + 5 if has_category else None
    total_capital: Decimal | None = None
    total_requirement: Decimal | None = None
    summed_capital = Decimal(0)
    summed_requirement = Decimal(0)
    parsed_rows: list[SofipoCapitalRow] = []
    locator = start_locator
    for cells in rows:
        if len(cells) < columns:
            continue
        total_label_index: int | None = None
        for index, cell in enumerate(cells):
            if cell and _normalize_text(cell).lower().startswith("total"):
                total_label_index = index
                break
        if total_label_index is not None:
            try:
                if total_label_index + 2 < len(cells):
                    total_capital = _parse_pdf_amount(cells[total_label_index + 1])
                    total_requirement = _parse_pdf_amount(cells[total_label_index + 2])
            except ValueError:
                _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization total row is unreadable.")
            continue
        code_position = _row_code_index(cells)
        if code_position is None:
            if _COMPANY_CODE_INSIDE_RE.search(_strip_all("".join(cells))) is not None:
                locator += 1
                parsed_rows.append(
                    SofipoCapitalRow(
                        code="",
                        printed_name=" ".join(cell for cell in cells if cell),
                        net_capital=None,
                        requirement=None,
                        nicap_percent=None,
                        category=None,
                        status="not_verified",
                        reason="unrecognized_company_code",
                        locator=locator,
                    )
                )
            continue
        locator += 1
        raw_code = _strip_all(cells[code_position])
        if code_position != code_index:
            parsed_rows.append(
                SofipoCapitalRow(
                    code=raw_code,
                    printed_name=" ".join(cell for cell in cells if cell),
                    net_capital=None,
                    requirement=None,
                    nicap_percent=None,
                    category=None,
                    status="not_verified",
                    reason="unrecognized_row_layout",
                    locator=locator,
                )
            )
            continue
        raw_name = cells[name_index] if name_index < len(cells) else ""
        raw_capital = cells[capital_index] if capital_index < len(cells) else ""
        raw_requirement = cells[requirement_index] if requirement_index < len(cells) else ""
        raw_percent = cells[percent_index] if percent_index < len(cells) else ""
        if category_index is not None and category_index < len(cells):
            raw_category = cells[category_index]
        else:
            raw_category = ""
        category_marker = _marker_value(raw_category)
        if category_marker is not None:
            category: str | None = None
        else:
            category = _normalize_text(raw_category) or None
        capital_marker = _marker_value(raw_capital)
        requirement_marker = _marker_value(raw_requirement)
        percent_marker = _marker_value(raw_percent)
        net_capital_value: Decimal | None = None
        requirement_value: Decimal | None = None
        percent_value: Decimal | None = None
        decimals = 0
        invalid_value = False
        try:
            if capital_marker is None:
                net_capital_value = _parse_pdf_amount(raw_capital)
            if requirement_marker is None:
                requirement_value = _parse_pdf_amount(raw_requirement)
        except ValueError:
            invalid_value = True
        if percent_marker is None:
            try:
                percent_value, decimals = _parse_pdf_percent(raw_percent)
            except ValueError:
                invalid_value = True
        if net_capital_value is not None:
            summed_capital += net_capital_value
        if requirement_value is not None:
            summed_requirement += requirement_value
        # CNBV writes a mark when it has no value. An empty cell is a reading failure.
        if "blank" in (capital_marker, requirement_marker, percent_marker):
            invalid_value = True
        if not invalid_value and (
            capital_marker is not None
            or requirement_marker is not None
            or percent_marker is not None
        ):
            marker_parts = []
            if capital_marker is not None:
                marker_parts.append(f"net_capital={capital_marker}")
            if requirement_marker is not None:
                marker_parts.append(f"requirement={requirement_marker}")
            if percent_marker is not None:
                marker_parts.append(f"nicap={percent_marker}")
            parsed_rows.append(
                SofipoCapitalRow(
                    code=raw_code,
                    printed_name=raw_name,
                    net_capital=None,
                    requirement=None,
                    nicap_percent=None,
                    category=category,
                    status="not_available",
                    reason=";".join(marker_parts),
                    locator=locator,
                )
            )
            continue
        if invalid_value:
            parsed_rows.append(
                SofipoCapitalRow(
                    code=raw_code,
                    printed_name=raw_name,
                    net_capital=None,
                    requirement=None,
                    nicap_percent=None,
                    category=category,
                    status="not_verified",
                    reason="unreadable_value",
                    locator=locator,
                )
            )
            continue
        if net_capital_value is None or requirement_value is None or percent_value is None:
            parsed_rows.append(
                SofipoCapitalRow(
                    code=raw_code,
                    printed_name=raw_name,
                    net_capital=None,
                    requirement=None,
                    nicap_percent=None,
                    category=category,
                    status="not_available",
                    reason="missing_value",
                    locator=locator,
                )
            )
            continue
        if requirement_value == 0:
            parsed_rows.append(
                SofipoCapitalRow(
                    code=raw_code,
                    printed_name=raw_name,
                    net_capital=None,
                    requirement=None,
                    nicap_percent=None,
                    category=category,
                    status="not_available",
                    reason="requirement=0",
                    locator=locator,
                )
            )
            continue
        if not _row_check(net_capital_value, requirement_value, percent_value, decimals):
            parsed_rows.append(
                SofipoCapitalRow(
                    code=raw_code,
                    printed_name=raw_name,
                    net_capital=None,
                    requirement=None,
                    nicap_percent=None,
                    category=category,
                    status="not_verified",
                    reason="nicap_row_check_failed",
                    locator=locator,
                )
            )
            continue
        parsed_rows.append(
            SofipoCapitalRow(
                code=raw_code,
                printed_name=raw_name,
                net_capital=net_capital_value,
                requirement=requirement_value,
                nicap_percent=percent_value,
                category=category,
                status="verified",
                reason=None,
                locator=locator,
            )
        )
    return (
        parsed_rows,
        total_capital,
        total_requirement,
        summed_capital,
        summed_requirement,
        locator,
    )


def parse_sofipo_capital(content: bytes, filename: str) -> SofipoCapitalResult:
    """Read one monthly CNBV SOFIPO capitalization PDF and verify each row."""
    if type(content) is not bytes:
        raise TypeError("content must be bytes")
    if type(filename) is not str:
        raise TypeError("filename must be str")
    if not content:
        _fail(_ERROR_EMPTY, "The capitalization PDF is empty.")
    if len(content) > _MAX_PDF_BYTES:
        _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization PDF exceeds its size limit.")
    match = _CAPITAL_FILENAME_RE.fullmatch(filename)
    if match is None:
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The filename is not an ICAP SOFIPO PDF name.")
    expected_period = match.group(1)
    if not content.startswith(b"%PDF-"):
        _fail(_ERROR_FILE_NOT_RECOGNIZED, "The file is not a PDF document.")
    try:
        with pdfplumber.open(io.BytesIO(content)) as document:
            if not document.pages:
                _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization PDF has no pages.")
            first_page = document.pages[0]
            printed_period = _extract_period_from_pdf(first_page)
            if printed_period != expected_period:
                _fail(
                    _ERROR_PERIOD_MISMATCH,
                    f"The PDF month {printed_period} does not match {expected_period}.",
                )
            all_rows: list[SofipoCapitalRow] = []
            total_capital: Decimal | None = None
            total_requirement: Decimal | None = None
            summed_capital = Decimal(0)
            summed_requirement = Decimal(0)
            locator = 0
            for page_number, page in enumerate(document.pages):
                bounds = _pdf_column_bounds(page)
                if len(bounds) - 1 not in (6, 7, 8):
                    if page_number == 0:
                        _fail(
                            _ERROR_TABLE_NOT_READABLE,
                            "The capitalization PDF table columns are unreadable.",
                        )
                    page_text = _strip_all(page.extract_text() or "")
                    if _COMPANY_CODE_INSIDE_RE.search(page_text) is not None:
                        _fail(
                            _ERROR_TABLE_NOT_READABLE,
                            f"Page {page_number + 1} has companies in unreadable columns.",
                        )
                    continue
                rows, cap, req, page_cap, page_req, locator = _parse_capital_page(
                    page, locator
                )
                all_rows.extend(rows)
                summed_capital += page_cap
                summed_requirement += page_req
                if cap is not None:
                    total_capital = cap
                if req is not None:
                    total_requirement = req
    except SofipoSourceError:
        raise
    except Exception:
        _fail(_ERROR_TABLE_NOT_READABLE, "The capitalization PDF could not be parsed.")
    tolerance = Decimal(max(1, len(all_rows)))
    if total_capital is None:
        net_difference = None
        capital_passed: bool | None = None
    else:
        net_difference = summed_capital - total_capital
        capital_passed = abs(net_difference) <= tolerance
    if total_requirement is None:
        req_difference = None
        requirement_passed: bool | None = None
    else:
        req_difference = summed_requirement - total_requirement
        requirement_passed = abs(req_difference) <= tolerance
    if capital_passed is None or requirement_passed is None:
        passed: bool | None = None
    else:
        passed = capital_passed and requirement_passed
    failed_checks: list[SofipoCheckFailure] = []
    if net_difference is not None and not capital_passed:
        failed_checks.append(
            SofipoCheckFailure(
                code="total_net_capital_difference",
                reason=f"difference={net_difference}",
                period=printed_period,
            )
        )
    if req_difference is not None and not requirement_passed:
        failed_checks.append(
            SofipoCheckFailure(
                code="total_requirement_difference",
                reason=f"difference={req_difference}",
                period=printed_period,
            )
        )
    total_check = SofipoTotalCheck(
        printed_net_capital=total_capital,
        printed_requirement=total_requirement,
        summed_net_capital=summed_capital,
        summed_requirement=summed_requirement,
        net_capital_difference=net_difference,
        requirement_difference=req_difference,
        tolerance=tolerance,
        passed=passed,
    )
    return SofipoCapitalResult(
        period=printed_period,
        rows=tuple(all_rows),
        total_check=total_check,
        failed_checks=tuple(failed_checks),
        source_file=filename,
        source_sha256=sha256(content).hexdigest(),
    )


def write_series_csv(path: Path, rows: list[dict[str, object]]) -> None:
    """Write series rows as UTF-8 CSV with the documented column order."""
    fieldnames = [
        "period",
        "company_code",
        "company_name",
        "concept",
        "value_mxn",
        "source_file",
        "sha256",
        "locator",
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def write_capital_csv(path: Path, rows: list[dict[str, object]]) -> None:
    """Write capital rows as UTF-8 CSV with the documented column order."""
    fieldnames = [
        "period",
        "company_code",
        "printed_name",
        "net_capital",
        "requirement",
        "nicap_percent",
        "category",
        "status",
        "reason",
        "source_file",
        "sha256",
        "locator",
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def iter_series_rows(
    result: SofipoSeriesResult,
    *,
    source_file: str,
    source_sha256: str,
) -> Iterator[dict[str, object]]:
    for item in result.values:
        yield {
            "period": item.period,
            "company_code": item.company_code,
            "company_name": item.company_name,
            "concept": item.concept,
            "value_mxn": str(item.value),
            "source_file": source_file,
            "sha256": source_sha256,
            "locator": item.locator,
        }


def iter_capital_rows(
    result: SofipoCapitalResult,
    *,
    source_file: str,
    source_sha256: str,
) -> Iterator[dict[str, object]]:
    for row in result.rows:
        yield {
            "period": result.period,
            "company_code": row.code,
            "printed_name": row.printed_name,
            "net_capital": "" if row.net_capital is None else str(row.net_capital),
            "requirement": "" if row.requirement is None else str(row.requirement),
            "nicap_percent": "" if row.nicap_percent is None else str(row.nicap_percent),
            "category": "" if row.category is None else row.category,
            "status": row.status,
            "reason": "" if row.reason is None else row.reason,
            "source_file": source_file,
            "sha256": source_sha256,
            "locator": row.locator,
        }
