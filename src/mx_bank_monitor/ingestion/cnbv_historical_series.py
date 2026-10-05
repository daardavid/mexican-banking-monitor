"""Strict historical-series row parser for the CNBV Banca Múltiple source.

The physical line reader splits decompressed blocks on CRLF without joining the
member. ``HistoricalSeriesReader`` parses caller-supplied blocks and does not
represent ZIP success. ``_scan_historical_series`` is internal. Its consumer is
provisional and must not commit or publish external state. A
``HistoricalSeriesScan`` is returned only after ``ZipMemberStream.result`` is set.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Final

from mx_bank_monitor.ingestion.discovery import (
    ArtifactMemberIntegrityError,
    SourceLayoutDriftError,
    SourceRowInvalidError,
)
from mx_bank_monitor.ingestion.zip_stream import ZipMemberStream, ZipMemberStreamResult

_MAX_PHYSICAL_LINE_BYTES: Final = 256
_MAX_CONTENT_BYTES: Final = _MAX_PHYSICAL_LINE_BYTES - 2
_CR: Final = 0x0D
_LF: Final = 0x0A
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
    if _DEC_RE.fullmatch(token) is None and _SCI_RE.fullmatch(token) is None:
        raise _RejectedToken("valor")
    value = Decimal(raw)
    if value.is_zero() and value.is_signed():
        raise _RejectedToken("negative_zero")
    return value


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


def _parse_valor(token: bytes, line_number: int) -> SourceNumber | None:
    if token == _QUOTED_EMPTY:
        return None
    if token == b"" or token.endswith(b","):
        raise _invalid(line_number, "trailing_delimiter", "valor")
    if b"," in token:
        raise _invalid(line_number, "extra_column", "valor")
    if token.startswith(b'"'):
        raise _invalid(line_number, "quoted_value", "valor")
    try:
        raw = token.decode("ascii")
    except UnicodeError:
        raise _invalid(line_number, "non_ascii", "valor") from None
    try:
        value = _validated_decimal(raw)
    except _RejectedToken as rejected:
        raise _invalid(line_number, rejected.reason, "valor") from None
    return SourceNumber(raw, value)


def _parse_row(content: bytes, line_number: int) -> HistoricalSeriesRow:
    sector, rest = _take_unquoted(content, line_number, "sector")
    idconcepto, rest = _take_unquoted(rest, line_number, "idconcepto")
    entidad, rest = _take_quoted(rest, line_number, "entidad")
    periodo_token, rest = _take_quoted(rest, line_number, "periodo")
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
        valor=_parse_valor(valor_token, line_number),
    )


class HistoricalSeriesReader:
    """Incremental reader over decompressed historical blocks.

    Rows from ``feed`` are provisional. Exhaust every ``feed`` call, then call
    ``finish``. This reader does not decide ZIP integrity.
    """

    __slots__ = ("_data_row_count", "_finished", "_header_seen", "_lines")

    def __init__(self) -> None:
        self._lines = _PhysicalLineReader()
        self._header_seen = False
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
            if _WHITESPACE.search(content) is not None:
                raise _invalid(line_number, "whitespace")
            if _LINE_BREAK.search(content) is not None:
                raise _invalid(line_number, "row_grammar")
            if not self._header_seen:
                if content != _HEADER:
                    raise SourceLayoutDriftError(
                        "The historical series header does not match the frozen source layout."
                    )
                self._header_seen = True
                continue
            row = _parse_row(content, line_number)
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
