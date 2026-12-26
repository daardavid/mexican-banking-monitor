"""Strict historical-series and catalog parsing for the CNBV Banca Múltiple source.

The physical line reader splits decompressed blocks on CRLF without joining the
member. ``HistoricalSeriesReader`` parses caller-supplied blocks and does not
represent ZIP success. ``_scan_historical_series`` is internal. Its consumer is
provisional and must not commit or publish external state. A
``HistoricalSeriesScan`` is returned only after ``ZipMemberStream.result`` is set.
``parse_historical_catalog_closure`` returns a public result only after catalog
parsing, catalog key integrity, full historical referential closure, historical
syntax, and ZIP integrity have all succeeded.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from decimal import Decimal
from enum import Enum
from types import MappingProxyType
from typing import Final

from mx_bank_monitor.config.models import SourceFormat
from mx_bank_monitor.ingestion.discovery import (
    ArtifactMemberIntegrityError,
    CatalogJoinError,
    ObservedRelease,
    SourceContractError,
    SourceLayoutDriftError,
    SourceRowInvalidError,
    ValidatedArtifact,
    ZipMemberStructure,
)
from mx_bank_monitor.ingestion.zip_stream import (
    ZipMemberStream,
    ZipMemberStreamResult,
    open_zip_member_stream,
)

_MAX_PHYSICAL_LINE_BYTES: Final = 256
_MAX_CONTENT_BYTES: Final = _MAX_PHYSICAL_LINE_BYTES - 2
_CR: Final = 0x0D
_LF: Final = 0x0A
_MEMBER_NAME: Final = "sh_datos_40.csv"
_HEADER: Final = b'"sector","idconcepto","entidad","periodo","saldo","valor"'
_SALDO_130: Final = b"130"
_SALDO_133: Final = b"133"
_SALDO_CODES: Final = frozenset({_SALDO_130, _SALDO_133})
_QUOTED_EMPTY: Final = b'""'

_LINE_BREAK: Final = re.compile(rb"[\r\n\x00\x80-\xff]")
_WHITESPACE: Final = re.compile(rb"[ \t\v\f]")
_SECTOR_RE: Final = re.compile(rb"40\Z")
_IDCONCEPTO_RE: Final = re.compile(rb"[0-9]{8}\Z")
_ENTIDAD_RE: Final = re.compile(rb"[0-9]{1,6}\Z")
_PERIOD_RE: Final = re.compile(rb"[1-9][0-9]{3}(?:0[1-9]|1[0-2])\Z")
_SALDO_RE: Final = re.compile(rb"(?:130|133)\Z")
_DEC_RE: Final = re.compile(rb"-?(?:0|[1-9][0-9]*)\.(?:0|[0-9]*[1-9])\Z")
_SCI_RE: Final = re.compile(rb"-?[1-9](?:\.[0-9]*[1-9])?e-[0-9]{2}\Z")
_FIXED_RE: Final = re.compile(rb"-?(?:0|[1-9][0-9]*)\.[0-9]{5}\Z")
_DIGITS_RE: Final = re.compile(rb"[0-9]+\Z")
_UTF8_BOM: Final = b"\xef\xbb\xbf"
_CONCEPT_ROLE: Final = "concept_catalog"
_INSTITUTION_ROLE: Final = "institution_catalog"
_HISTORICAL_ROLE: Final = "historical_series_data"
_CONCEPT_HEADER: Final = (
    '"sector","idtema","idconcepto","descripcion","nivel","indicador","orden"'
)
_INSTITUTION_HEADER: Final = '"sector","entidad","nombre_entidad","grupo","nombre_grupo","orden"'
_CATALOG_LABEL: Final = {
    _CONCEPT_ROLE: "Concept catalog",
    _INSTITUTION_ROLE: "Institution catalog",
}
_HEADER_ERROR: Final = {
    _CONCEPT_ROLE: "The concept catalog header does not match the frozen source layout.",
    _INSTITUTION_ROLE: "The institution catalog header does not match the frozen source layout.",
}


class _RejectedToken(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def _invalid(line_number: int, reason: str, field: str | None = None) -> SourceRowInvalidError:
    if field is None:
        summary = f"Historical series line {line_number} is invalid ({reason})."
    else:
        summary = f"Historical series line {line_number} field {field} is invalid ({reason})."
    return SourceRowInvalidError(summary)


def _ascii_token(raw: str, label: str) -> bytes:
    if type(raw) is not str:
        raise TypeError(f"{label} must be str")
    try:
        return raw.encode("ascii")
    except UnicodeError:
        raise ValueError(f"{label} is not a valid source token") from None


def _validated_period(raw: str) -> tuple[int, int]:
    token = _ascii_token(raw, "SourcePeriod")
    if _PERIOD_RE.fullmatch(token) is None:
        raise ValueError("SourcePeriod is not a valid source period")
    return int(token[:4]), int(token[4:])


def _validated_decimal(raw: str) -> Decimal:
    token = _ascii_token(raw, "SourceNumber")
    fixed = _FIXED_RE.fullmatch(token) is not None
    if not fixed and not _is_shortest_number(token):
        raise _RejectedToken("valor")
    value = Decimal(raw)
    if value.is_zero() and value.is_signed():
        if not fixed:
            raise _RejectedToken("negative_zero")
        # The fixed layout prints a tiny negative value as -0.00000. It is zero.
        return value.copy_abs()
    return value


def _is_shortest_number(token: bytes) -> bool:
    return _DEC_RE.fullmatch(token) is not None or _SCI_RE.fullmatch(token) is not None


def _require_token(value: object, pattern: re.Pattern[bytes], message: str) -> None:
    if type(value) is not str:
        raise TypeError(message)
    try:
        token = value.encode("ascii")
    except UnicodeError:
        raise ValueError(message) from None
    if pattern.fullmatch(token) is None:
        raise ValueError(message)


@dataclass(frozen=True, slots=True)
class SourcePeriod:
    """Month token from the source. This is not a calendar date."""

    raw: str
    year: int
    month: int

    def __post_init__(self) -> None:
        if type(self.raw) is not str or type(self.year) is not int or type(self.month) is not int:
            raise TypeError("SourcePeriod fields have invalid types")
        year, month = _validated_period(self.raw)
        if self.year != year or self.month != month:
            raise ValueError("SourcePeriod fields are inconsistent")

    @classmethod
    def parse(cls, raw: str) -> SourcePeriod:
        year, month = _validated_period(raw)
        return cls(raw, year, month)


@dataclass(frozen=True, slots=True)
class SourceNumber:
    """Exact source measurement token and the ``Decimal`` it denotes."""

    raw: str
    value: Decimal

    def __post_init__(self) -> None:
        if type(self.raw) is not str or type(self.value) is not Decimal:
            raise TypeError("SourceNumber fields have invalid types")
        try:
            expected = _validated_decimal(self.raw)
        except _RejectedToken:
            raise ValueError("SourceNumber is not a valid source number") from None
        if self.value.is_zero() and self.value.is_signed():
            raise ValueError("SourceNumber is negative zero")
        if self.value != expected:
            raise ValueError("SourceNumber fields are inconsistent")

    @classmethod
    def parse(cls, raw: str) -> SourceNumber:
        try:
            value = _validated_decimal(raw)
        except _RejectedToken:
            raise ValueError("SourceNumber is not a valid source number") from None
        return cls(raw, value)


@dataclass(frozen=True, slots=True)
class HistoricalSeriesRow:
    """One source row. Identity excludes ``valor``."""

    line_number: int
    sector: str
    idconcepto: str
    entidad: str
    periodo: SourcePeriod
    saldo: str
    valor: SourceNumber | None

    def __post_init__(self) -> None:
        if type(self.line_number) is not int:
            raise TypeError("line_number must be an int")
        if self.line_number < 1:
            raise ValueError("line_number must be positive")
        _require_token(self.sector, _SECTOR_RE, "sector must be the source token 40")
        _require_token(self.idconcepto, _IDCONCEPTO_RE, "idconcepto must be 8 digits")
        _require_token(self.entidad, _ENTIDAD_RE, "entidad must be 1 to 6 digits")
        if type(self.periodo) is not SourcePeriod:
            raise TypeError("periodo must be a SourcePeriod")
        _require_token(self.saldo, _SALDO_RE, "saldo must be an allowed source code")
        if self.valor is not None and type(self.valor) is not SourceNumber:
            raise TypeError("valor must be a SourceNumber or None")

    @property
    def source_identity(self) -> tuple[str, str, str, str, str]:
        """Five-field source identity. ``valor`` is not included."""
        return (self.sector, self.idconcepto, self.entidad, self.periodo.raw, self.saldo)


class _PhysicalLineReader:
    """Split decompressed blocks into CRLF records of at most 256 bytes."""

    __slots__ = ("_next_line_number", "_pending", "_saw_cr")

    def __init__(self) -> None:
        self._pending = bytearray()
        self._saw_cr = False
        self._next_line_number = 1

    def feed(self, block: bytes) -> Iterator[tuple[int, bytes]]:
        if type(block) is not bytes:
            raise TypeError("decompressed historical block must be bytes")
        position = 0
        length = len(block)
        while position < length:
            if self._saw_cr:
                byte = block[position]
                position += 1
                self._saw_cr = False
                if byte != _LF:
                    raise _invalid(self._next_line_number, "bare_cr")
                self._pending.append(_CR)
                self._pending.append(_LF)
                line_number = self._next_line_number
                self._next_line_number += 1
                line = bytes(self._pending)
                self._pending.clear()
                yield line_number, line
                continue
            match = _LINE_BREAK.search(block, position)
            end = length if match is None else match.start()
            chunk = block[position:end]
            if len(self._pending) + len(chunk) > _MAX_CONTENT_BYTES:
                raise _invalid(self._next_line_number, "overlong_line")
            if chunk:
                self._pending.extend(chunk)
            if match is None:
                return
            byte = block[end]
            position = end + 1
            if byte == _CR:
                self._saw_cr = True
                continue
            if byte == _LF:
                raise _invalid(self._next_line_number, "bare_lf")
            if byte == 0:
                raise _invalid(self._next_line_number, "nul")
            raise _invalid(self._next_line_number, "non_ascii")

    def finish(self) -> None:
        if self._saw_cr:
            raise _invalid(self._next_line_number, "bare_cr")
        if self._pending:
            raise _invalid(self._next_line_number, "missing_final_crlf")


def _take_unquoted(data: bytes, line_number: int, field: str) -> tuple[bytes, bytes]:
    comma = data.find(b",")
    if comma <= 0:
        raise _invalid(line_number, "missing_column", field)
    token = data[:comma]
    if b'"' in token:
        raise _invalid(line_number, "quoting", field)
    return token, data[comma + 1 :]


def _take_quoted(data: bytes, line_number: int, field: str) -> tuple[bytes, bytes]:
    if not data.startswith(b'"'):
        raise _invalid(line_number, "quoting", field)
    close = data.find(b'"', 1)
    if close < 0 or close + 1 >= len(data) or data[close + 1] != 0x2C:
        raise _invalid(line_number, "quoting", field)
    return data[1:close], data[close + 2 :]


class _RowLayout(Enum):
    """How CNBV writes ``periodo`` and ``valor``. One file uses one layout for every row."""

    QUOTED = "quoted"
    FIXED = "fixed"


def _parse_valor(token: bytes, line_number: int, layout: _RowLayout) -> SourceNumber | None:
    if token == (_QUOTED_EMPTY if layout is _RowLayout.QUOTED else b""):
        return None
    if token == b"" or token.endswith(b","):
        raise _invalid(line_number, "trailing_delimiter", "valor")
    if b"," in token:
        raise _invalid(line_number, "extra_column", "valor")
    if token.startswith(b'"'):
        raise _invalid(line_number, "quoted_value", "valor")
    if layout is _RowLayout.FIXED:
        if _FIXED_RE.fullmatch(token) is None:
            raise _invalid(line_number, "valor", "valor")
    elif _FIXED_RE.fullmatch(token) is not None and not _is_shortest_number(token):
        raise _invalid(line_number, "valor", "valor")
    try:
        raw = token.decode("ascii")
    except UnicodeError:
        raise _invalid(line_number, "non_ascii", "valor") from None
    try:
        value = _validated_decimal(raw)
    except _RejectedToken as rejected:
        raise _invalid(line_number, rejected.reason, "valor") from None
    return SourceNumber(raw, value)


def _row_layout(content: bytes, line_number: int) -> _RowLayout:
    _, rest = _take_unquoted(content, line_number, "sector")
    _, rest = _take_unquoted(rest, line_number, "idconcepto")
    _, rest = _take_quoted(rest, line_number, "entidad")
    return _RowLayout.QUOTED if rest.startswith(b'"') else _RowLayout.FIXED


def _parse_row(content: bytes, line_number: int, layout: _RowLayout) -> HistoricalSeriesRow:
    sector, rest = _take_unquoted(content, line_number, "sector")
    idconcepto, rest = _take_unquoted(rest, line_number, "idconcepto")
    entidad, rest = _take_quoted(rest, line_number, "entidad")
    take_periodo = _take_quoted if layout is _RowLayout.QUOTED else _take_unquoted
    periodo_token, rest = take_periodo(rest, line_number, "periodo")
    saldo, valor_token = _take_unquoted(rest, line_number, "saldo")
    if sector != b"40":
        raise _invalid(line_number, "sector", "sector")
    if _IDCONCEPTO_RE.fullmatch(idconcepto) is None:
        raise _invalid(line_number, "idconcepto", "idconcepto")
    if _ENTIDAD_RE.fullmatch(entidad) is None:
        raise _invalid(line_number, "entidad", "entidad")
    try:
        periodo = SourcePeriod.parse(periodo_token.decode("ascii"))
    except (UnicodeError, ValueError):
        raise _invalid(line_number, "periodo", "periodo") from None
    if saldo not in _SALDO_CODES:
        raise _invalid(line_number, "unknown_saldo", "saldo")
    return HistoricalSeriesRow(
        line_number=line_number,
        sector=sector.decode("ascii"),
        idconcepto=idconcepto.decode("ascii"),
        entidad=entidad.decode("ascii"),
        periodo=periodo,
        saldo=saldo.decode("ascii"),
        valor=_parse_valor(valor_token, line_number, layout),
    )


class HistoricalSeriesReader:
    """Incremental reader over decompressed historical blocks.

    Rows from ``feed`` are provisional. Exhaust every ``feed`` call, then call
    ``finish``. This reader does not decide ZIP integrity. The first data row fixes the
    layout, and every later row must follow it.
    """

    __slots__ = ("_data_row_count", "_finished", "_header_seen", "_layout", "_lines")

    def __init__(self) -> None:
        self._lines = _PhysicalLineReader()
        self._header_seen = False
        self._layout: _RowLayout | None = None
        self._finished = False
        self._data_row_count = 0

    @property
    def data_row_count(self) -> int:
        return self._data_row_count

    def feed(self, block: bytes) -> Iterator[HistoricalSeriesRow]:
        if self._finished:
            raise SourceRowInvalidError("The historical series reader is already finished.")
        for line_number, line in self._lines.feed(block):
            content = line[:-2]
            if content == b"":
                raise _invalid(line_number, "blank_line")
            if not self._header_seen:
                if content != _HEADER:
                    raise SourceLayoutDriftError(
                        "The historical series header does not match the frozen source layout."
                    )
                self._header_seen = True
                continue
            if _WHITESPACE.search(content) is not None:
                raise _invalid(line_number, "whitespace")
            if _LINE_BREAK.search(content) is not None:
                raise _invalid(line_number, "row_grammar")
            if self._layout is None:
                self._layout = _row_layout(content, line_number)
            row = _parse_row(content, line_number, self._layout)
            self._data_row_count += 1
            yield row

    def finish(self) -> None:
        if self._finished:
            raise SourceRowInvalidError("The historical series reader is already finished.")
        self._finished = True
        self._lines.finish()
        if not self._header_seen:
            raise SourceLayoutDriftError(
                "The historical series header does not match the frozen source layout."
            )


@dataclass(frozen=True, slots=True)
class HistoricalSeriesScan:
    """Successful historical scan. Rows are not retained."""

    stream_result: ZipMemberStreamResult
    data_row_count: int

    def __post_init__(self) -> None:
        if type(self.stream_result) is not ZipMemberStreamResult:
            raise TypeError("stream_result must be a ZipMemberStreamResult")
        if type(self.data_row_count) is not int or self.data_row_count < 0:
            raise ValueError("data_row_count must be a non-negative integer")


def _scan_historical_series(
    stream: ZipMemberStream,
    on_row: Callable[[HistoricalSeriesRow], None],
) -> HistoricalSeriesScan:
    """Internal provisional scan of one historical ZIP member.

    ``on_row`` is an internal consumer. Every row it sees is provisional. It
    must not commit or publish external authoritative state. Scratch state is
    owned by the enclosing operation and must be discarded if this function
    raises. A returned ``HistoricalSeriesScan`` exists only after
    ``stream.result`` is set. This function does not retain rows.
    """
    if type(stream) is not ZipMemberStream:
        raise TypeError("stream must be a ZipMemberStream")
    if not callable(on_row):
        raise TypeError("on_row must be callable")
    reader = HistoricalSeriesReader()
    for block in stream:
        for row in reader.feed(block):
            on_row(row)
    reader.finish()
    result = stream.result
    if result is None:
        raise ArtifactMemberIntegrityError("The ZIP member stream did not complete.")
    return HistoricalSeriesScan(stream_result=result, data_row_count=reader.data_row_count)


def _catalog_invalid(
    role: str, line_number: int, reason: str, field_name: str | None = None
) -> SourceRowInvalidError:
    label = _CATALOG_LABEL[role]
    if field_name is None:
        summary = f"{label} line {line_number} is invalid ({reason})."
    else:
        summary = f"{label} line {line_number} field {field_name} is invalid ({reason})."
    return SourceRowInvalidError(summary)


def _require_label(value: object, message: str) -> None:
    if type(value) is not str or any(char in value for char in '"\r\n\x00'):
        raise ValueError(message)


def _decode_catalog(content: bytes, role: str) -> str:
    if type(content) is not bytes:
        raise TypeError("catalog content must be bytes")
    if content.startswith(_UTF8_BOM):
        raise _catalog_invalid(role, 1, "bom")
    nul = content.find(b"\x00")
    if nul >= 0:
        raise _catalog_invalid(role, content.count(b"\n", 0, nul) + 1, "nul")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise _catalog_invalid(role, content.count(b"\n", 0, exc.start) + 1, "utf8") from None


def _catalog_records(content: bytes, role: str) -> tuple[tuple[int, str], ...]:
    text = _decode_catalog(content, role)
    records: list[tuple[int, str]] = []
    line_number = 1
    start = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char == "\n":
            raise _catalog_invalid(role, line_number, "bare_lf")
        if char == "\r":
            if index + 1 >= length or text[index + 1] != "\n":
                raise _catalog_invalid(role, line_number, "bare_cr")
            record = text[start:index]
            if record == "":
                raise _catalog_invalid(role, line_number, "blank_line")
            records.append((line_number, record))
            index += 2
            start = index
            line_number += 1
            continue
        index += 1
    if start != length:
        raise _catalog_invalid(role, line_number, "missing_final_crlf")
    if not records:
        raise SourceLayoutDriftError(_HEADER_ERROR[role])
    return tuple(records)


def _take_unquoted_text(
    data: str, line_number: int, role: str, field_name: str
) -> tuple[str, str]:
    comma = data.find(",")
    if comma <= 0:
        raise _catalog_invalid(role, line_number, "missing_column", field_name)
    token = data[:comma]
    if '"' in token:
        raise _catalog_invalid(role, line_number, "quoting", field_name)
    return token, data[comma + 1 :]


def _take_quoted_text(
    data: str, line_number: int, role: str, field_name: str
) -> tuple[str, str]:
    if not data.startswith('"'):
        raise _catalog_invalid(role, line_number, "quoting", field_name)
    close = data.find('"', 1)
    if close < 0:
        raise _catalog_invalid(role, line_number, "quoting", field_name)
    if close + 1 >= len(data):
        raise _catalog_invalid(role, line_number, "missing_column", field_name)
    if data[close + 1] != ",":
        raise _catalog_invalid(role, line_number, "quoting", field_name)
    return data[1:close], data[close + 2 :]


def _last_digits(data: str, line_number: int, role: str, field_name: str) -> str:
    if data.endswith(","):
        raise _catalog_invalid(role, line_number, "trailing_delimiter", field_name)
    if "," in data:
        raise _catalog_invalid(role, line_number, "extra_column", field_name)
    if data == "":
        raise _catalog_invalid(role, line_number, "missing_column", field_name)
    if '"' in data:
        raise _catalog_invalid(role, line_number, "quoting", field_name)
    return data


def _require_ascii(
    value: str, pattern: re.Pattern[bytes], line_number: int, role: str, field_name: str
) -> None:
    try:
        token = value.encode("ascii")
    except UnicodeError:
        token = b""
    if pattern.fullmatch(token) is None:
        raise _catalog_invalid(role, line_number, field_name, field_name)


@dataclass(frozen=True, slots=True)
class ConceptCatalogRow:
    """One concept-catalog source row. Identity is ``(sector, idconcepto)``."""

    line_number: int
    sector: str
    idtema: str
    idconcepto: str
    descripcion: str
    nivel: str
    indicador: str
    orden: str

    def __post_init__(self) -> None:
        if type(self.line_number) is not int:
            raise TypeError("line_number must be an int")
        if self.line_number < 1:
            raise ValueError("line_number must be positive")
        _require_token(self.sector, _SECTOR_RE, "sector must be the source token 40")
        _require_token(self.idtema, _DIGITS_RE, "idtema must be an ASCII digit token")
        _require_token(self.idconcepto, _IDCONCEPTO_RE, "idconcepto must be 8 digits")
        _require_label(self.descripcion, "descripcion must be verbatim source text")
        _require_token(self.nivel, _DIGITS_RE, "nivel must be an ASCII digit token")
        _require_token(self.indicador, _DIGITS_RE, "indicador must be an ASCII digit token")
        _require_token(self.orden, _DIGITS_RE, "orden must be an ASCII digit token")

    @property
    def catalog_key(self) -> tuple[str, str]:
        return (self.sector, self.idconcepto)


@dataclass(frozen=True, slots=True)
class InstitutionCatalogRow:
    """One institution-catalog source row. Identity is ``(sector, entidad)``."""

    line_number: int
    sector: str
    entidad: str
    nombre_entidad: str
    grupo: str
    nombre_grupo: str
    orden: str

    def __post_init__(self) -> None:
        if type(self.line_number) is not int:
            raise TypeError("line_number must be an int")
        if self.line_number < 1:
            raise ValueError("line_number must be positive")
        _require_token(self.sector, _SECTOR_RE, "sector must be the source token 40")
        _require_token(self.entidad, _ENTIDAD_RE, "entidad must be 1 to 6 digits")
        _require_label(self.nombre_entidad, "nombre_entidad must be verbatim source text")
        _require_token(self.grupo, _DIGITS_RE, "grupo must be an ASCII digit token")
        _require_label(self.nombre_grupo, "nombre_grupo must be verbatim source text")
        _require_token(self.orden, _DIGITS_RE, "orden must be an ASCII digit token")

    @property
    def catalog_key(self) -> tuple[str, str]:
        return (self.sector, self.entidad)


@dataclass(frozen=True, slots=True)
class ConceptCatalog:
    """Materialized concept catalog and its exact key index."""

    rows: tuple[ConceptCatalogRow, ...]
    by_key: MappingProxyType[tuple[str, str], ConceptCatalogRow] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if type(self.rows) is not tuple or any(
            type(row) is not ConceptCatalogRow for row in self.rows
        ):
            raise TypeError("rows must be a tuple of ConceptCatalogRow")
        index: dict[tuple[str, str], ConceptCatalogRow] = {}
        for row in self.rows:
            key = row.catalog_key
            if key in index:
                raise CatalogJoinError(
                    f"Concept catalog line {row.line_number} repeats a catalog key."
                )
            index[key] = row
        object.__setattr__(self, "by_key", MappingProxyType(index))


@dataclass(frozen=True, slots=True)
class InstitutionCatalog:
    """Materialized institution catalog and its exact key index."""

    rows: tuple[InstitutionCatalogRow, ...]
    by_key: MappingProxyType[tuple[str, str], InstitutionCatalogRow] = field(
        init=False, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        if type(self.rows) is not tuple or any(
            type(row) is not InstitutionCatalogRow for row in self.rows
        ):
            raise TypeError("rows must be a tuple of InstitutionCatalogRow")
        index: dict[tuple[str, str], InstitutionCatalogRow] = {}
        for row in self.rows:
            key = row.catalog_key
            if key in index:
                raise CatalogJoinError(
                    f"Institution catalog line {row.line_number} repeats a catalog key."
                )
            index[key] = row
        object.__setattr__(self, "by_key", MappingProxyType(index))


def _require_catalog_header(
    records: tuple[tuple[int, str], ...], header: str, role: str
) -> None:
    if not records or records[0][1] != header:
        raise SourceLayoutDriftError(_HEADER_ERROR[role])


def _concept_row(line_number: int, content: str) -> ConceptCatalogRow:
    role = _CONCEPT_ROLE
    sector, rest = _take_unquoted_text(content, line_number, role, "sector")
    idtema, rest = _take_unquoted_text(rest, line_number, role, "idtema")
    idconcepto, rest = _take_unquoted_text(rest, line_number, role, "idconcepto")
    descripcion, rest = _take_quoted_text(rest, line_number, role, "descripcion")
    nivel, rest = _take_unquoted_text(rest, line_number, role, "nivel")
    indicador, rest = _take_unquoted_text(rest, line_number, role, "indicador")
    orden = _last_digits(rest, line_number, role, "orden")
    _require_ascii(sector, _SECTOR_RE, line_number, role, "sector")
    _require_ascii(idtema, _DIGITS_RE, line_number, role, "idtema")
    _require_ascii(idconcepto, _IDCONCEPTO_RE, line_number, role, "idconcepto")
    _require_ascii(nivel, _DIGITS_RE, line_number, role, "nivel")
    _require_ascii(indicador, _DIGITS_RE, line_number, role, "indicador")
    _require_ascii(orden, _DIGITS_RE, line_number, role, "orden")
    if any(char in descripcion for char in '"\r\n\x00'):
        raise _catalog_invalid(role, line_number, "quoting", "descripcion")
    return ConceptCatalogRow(
        line_number=line_number,
        sector=sector,
        idtema=idtema,
        idconcepto=idconcepto,
        descripcion=descripcion,
        nivel=nivel,
        indicador=indicador,
        orden=orden,
    )


def _institution_row(line_number: int, content: str) -> InstitutionCatalogRow:
    role = _INSTITUTION_ROLE
    sector, rest = _take_unquoted_text(content, line_number, role, "sector")
    entidad, rest = _take_quoted_text(rest, line_number, role, "entidad")
    nombre_entidad, rest = _take_quoted_text(rest, line_number, role, "nombre_entidad")
    grupo, rest = _take_unquoted_text(rest, line_number, role, "grupo")
    nombre_grupo, rest = _take_quoted_text(rest, line_number, role, "nombre_grupo")
    orden = _last_digits(rest, line_number, role, "orden")
    _require_ascii(sector, _SECTOR_RE, line_number, role, "sector")
    _require_ascii(entidad, _ENTIDAD_RE, line_number, role, "entidad")
    _require_ascii(grupo, _DIGITS_RE, line_number, role, "grupo")
    _require_ascii(orden, _DIGITS_RE, line_number, role, "orden")
    if any(char in nombre_entidad for char in '"\r\n\x00'):
        raise _catalog_invalid(role, line_number, "quoting", "nombre_entidad")
    if any(char in nombre_grupo for char in '"\r\n\x00'):
        raise _catalog_invalid(role, line_number, "quoting", "nombre_grupo")
    return InstitutionCatalogRow(
        line_number=line_number,
        sector=sector,
        entidad=entidad,
        nombre_entidad=nombre_entidad,
        grupo=grupo,
        nombre_grupo=nombre_grupo,
        orden=orden,
    )


def _require_role_artifact(
    artifact: ValidatedArtifact, role: str, artifact_format: SourceFormat
) -> None:
    if type(artifact) is not ValidatedArtifact:
        raise TypeError("artifact must be a ValidatedArtifact")
    if artifact.artifact_role != role or artifact.artifact_format is not artifact_format:
        raise SourceContractError(
            f"required artifact role {role} was not observed in its format"
        )


def parse_concept_catalog(artifact: ValidatedArtifact) -> ConceptCatalog:
    """Parse one ``concept_catalog`` artifact into an exact concept index."""
    _require_role_artifact(artifact, _CONCEPT_ROLE, SourceFormat.CSV)
    records = _catalog_records(artifact.content, _CONCEPT_ROLE)
    _require_catalog_header(records, _CONCEPT_HEADER, _CONCEPT_ROLE)
    return ConceptCatalog(
        tuple(_concept_row(line_number, content) for line_number, content in records[1:])
    )


def parse_institution_catalog(artifact: ValidatedArtifact) -> InstitutionCatalog:
    """Parse one ``institution_catalog`` artifact into an exact institution index."""
    _require_role_artifact(artifact, _INSTITUTION_ROLE, SourceFormat.CSV)
    records = _catalog_records(artifact.content, _INSTITUTION_ROLE)
    _require_catalog_header(records, _INSTITUTION_HEADER, _INSTITUTION_ROLE)
    return InstitutionCatalog(
        tuple(_institution_row(line_number, content) for line_number, content in records[1:])
    )


def _release_artifact(
    release: ObservedRelease, role: str, artifact_format: SourceFormat
) -> ValidatedArtifact:
    found = tuple(item for item in release.artifacts if item.artifact_role == role)
    if len(found) != 1 or found[0].artifact_format is not artifact_format:
        raise SourceContractError(
            f"required artifact role {role} was not observed in its format"
        )
    return found[0]


class _ClosureScratch:
    """Bounded catalog-key closure. It retains no historical rows."""

    __slots__ = ("_concept_keys", "_concepts", "_institution_keys", "_institutions")

    def __init__(self, concepts: ConceptCatalog, institutions: InstitutionCatalog) -> None:
        self._concepts = concepts
        self._institutions = institutions
        self._concept_keys: set[tuple[str, str]] = set()
        self._institution_keys: set[tuple[str, str]] = set()

    def observe(self, row: HistoricalSeriesRow) -> None:
        concept_key = (row.sector, row.idconcepto)
        if concept_key not in self._concepts.by_key:
            raise CatalogJoinError(
                f"Historical series line {row.line_number} concept key has no catalog match."
            )
        institution_key = (row.sector, row.entidad)
        if institution_key not in self._institutions.by_key:
            raise CatalogJoinError(
                f"Historical series line {row.line_number} institution key has no catalog match."
            )
        self._concept_keys.add(concept_key)
        self._institution_keys.add(institution_key)

    @property
    def concept_count(self) -> int:
        return len(self._concept_keys)

    @property
    def institution_count(self) -> int:
        return len(self._institution_keys)


@dataclass(frozen=True, slots=True)
class HistoricalCatalogClosure:
    """Successful catalog closure. Historical rows are not retained."""

    concept_catalog: ConceptCatalog
    institution_catalog: InstitutionCatalog
    historical_scan: HistoricalSeriesScan
    matched_concept_key_count: int
    matched_institution_key_count: int

    def __post_init__(self) -> None:
        if type(self.concept_catalog) is not ConceptCatalog:
            raise TypeError("concept_catalog must be a ConceptCatalog")
        if type(self.institution_catalog) is not InstitutionCatalog:
            raise TypeError("institution_catalog must be an InstitutionCatalog")
        if type(self.historical_scan) is not HistoricalSeriesScan:
            raise TypeError("historical_scan must be a HistoricalSeriesScan")
        if type(self.matched_concept_key_count) is not int or not (
            0 <= self.matched_concept_key_count <= len(self.concept_catalog.rows)
        ):
            raise ValueError("matched_concept_key_count is outside the catalog")
        if type(self.matched_institution_key_count) is not int or not (
            0 <= self.matched_institution_key_count <= len(self.institution_catalog.rows)
        ):
            raise ValueError("matched_institution_key_count is outside the catalog")
        if self.matched_concept_key_count > self.historical_scan.data_row_count:
            raise ValueError("matched_concept_key_count exceeds the historical scan")
        if self.matched_institution_key_count > self.historical_scan.data_row_count:
            raise ValueError("matched_institution_key_count exceeds the historical scan")


def _ignore_row(row: HistoricalSeriesRow) -> None:
    return None


def _historical_catalog_closure(
    release: ObservedRelease,
    observe: Callable[[HistoricalSeriesRow], None],
) -> HistoricalCatalogClosure:
    """Internal one-pass closure over one observed release.

    ``observe`` sees each row only after that row has resolved in both
    catalogs. Every row it sees is provisional. It must keep only discardable
    local scratch and must not commit or publish external state. A returned
    closure exists only after ZIP integrity and full referential closure.
    """
    if type(release) is not ObservedRelease:
        raise TypeError("release must be an ObservedRelease")
    if not callable(observe):
        raise TypeError("observe must be callable")
    concept_catalog = parse_concept_catalog(
        _release_artifact(release, _CONCEPT_ROLE, SourceFormat.CSV)
    )
    institution_catalog = parse_institution_catalog(
        _release_artifact(release, _INSTITUTION_ROLE, SourceFormat.CSV)
    )
    historical = _release_artifact(release, _HISTORICAL_ROLE, SourceFormat.ZIP)
    structure = historical.structure
    if type(structure) is not ZipMemberStructure:
        raise SourceContractError(
            "required artifact role historical_series_data was not observed in its format"
        )
    if structure.member_name != _MEMBER_NAME:
        raise SourceLayoutDriftError("The ZIP member is not the expected historical member.")
    scratch = _ClosureScratch(concept_catalog, institution_catalog)

    def on_row(row: HistoricalSeriesRow) -> None:
        scratch.observe(row)
        observe(row)

    with open_zip_member_stream(historical.content, member_name=_MEMBER_NAME) as stream:
        scan = _scan_historical_series(stream, on_row)
    return HistoricalCatalogClosure(
        concept_catalog=concept_catalog,
        institution_catalog=institution_catalog,
        historical_scan=scan,
        matched_concept_key_count=scratch.concept_count,
        matched_institution_key_count=scratch.institution_count,
    )


def parse_historical_catalog_closure(release: ObservedRelease) -> HistoricalCatalogClosure:
    """Close one observed release only after every historical row resolves.

    The release supplies all three required artifacts from the same snapshot.
    Catalog rows are materialized. Historical rows are streamed and discarded.
    A returned result exists only after ZIP integrity and referential closure.
    """
    return _historical_catalog_closure(release, _ignore_row)
