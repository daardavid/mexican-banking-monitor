"""Offline tests for the strict CNBV historical-series row parser."""

from __future__ import annotations

import io
import operator
import re
import struct
import zipfile
import zlib
from dataclasses import fields
from decimal import Decimal, getcontext
from pathlib import Path

import pytest

import mx_bank_monitor.ingestion as ingestion
from mx_bank_monitor.ingestion import cnbv_historical_series as historical
from mx_bank_monitor.ingestion.cnbv_historical_series import (
    HistoricalSeriesReader,
    HistoricalSeriesRow,
    SourceNumber,
    SourcePeriod,
    _scan_historical_series,
)
from mx_bank_monitor.ingestion.cnbv_portfolio import HISTORICAL_SERIES_HEADER
from mx_bank_monitor.ingestion.discovery import (
    ArtifactMemberIntegrityError,
    SourceLayoutDriftError,
    SourceRowInvalidError,
)
from mx_bank_monitor.ingestion.zip_stream import open_zip_member_stream

MEMBER = "sh_datos_40.csv"
_MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "mx_bank_monitor"
    / "ingestion"
    / "cnbv_historical_series.py"
)
_HEADER_LINE = HISTORICAL_SERIES_HEADER.encode("ascii") + b"\r\n"
_ACCEPTED_NUMBERS = (
    "0.0",
    "1.0",
    "10.0",
    "1.01",
    "0.0123",
    "-1.0",
    "-0.5",
    "62516525208.00001",
    "8.272e-05",
    "-2.78e-06",
    "1e-05",
    "1.2e-05",
)
_REJECTED_NUMBERS = (
    "1",
    "00.1",
    "01.0",
    ".5",
    "5.",
    "+1.0",
    "1E-05",
    "1e-5",
    "1e+05",
    "1,000.0",
    " 1.0",
    "1.0 ",
    "NaN",
    "Infinity",
    "-Infinity",
    "nan",
    "\uff11.0",
    "-0.0",
    "-0.00",
    '"1.0"',
    "1.50",
    "0.00",
    "-1.20",
    "1.0e-05",
    "1.20e-05",
    "0e-05",
    "10e-05",
    "1e-005",
)
_ACCEPTED_PERIODS = (
    ("100001", 1000, 1),
    ("100012", 1000, 12),
    ("999901", 9999, 1),
    ("999912", 9999, 12),
    ("200012", 2000, 12),
    ("202604", 2026, 4),
    ("202612", 2026, 12),
)
_REJECTED_PERIODS = (
    "202600",
    "202613",
    "20261",
    "2026001",
    "2026-04",
    "020604",
    "2026ab",
    "202604 ",
    " 202604",
    "20260\u0661",
    "\uff12\uff10\uff12\uff16\uff10\uff14",
)


def _row(
    *,
    sector: str = "40",
    idconcepto: str = "00000042",
    entidad: str = "000123",
    periodo: str = "200012",
    saldo: str = "130",
    valor: str = "1.0",
) -> bytes:
    body = f'{sector},{idconcepto},"{entidad}","{periodo}",{saldo},{valor}'
    return body.encode("ascii") + b"\r\n"


def _fixed_row(*, periodo: str = "200012", saldo: str = "130", valor: str = "1.00000") -> bytes:
    """A row as CNBV writes it since its 2026-11-27 file."""
    return f'40,00000042,"000123",{periodo},{saldo},{valor}\r\n'.encode("ascii")


def _document(*rows: bytes) -> bytes:
    return _HEADER_LINE + b"".join(rows)


def _parse(payload: bytes) -> list[HistoricalSeriesRow]:
    return _parse_parts([payload])


def _parse_parts(parts: list[bytes]) -> list[HistoricalSeriesRow]:
    reader = HistoricalSeriesReader()
    rows: list[HistoricalSeriesRow] = []
    for part in parts:
        rows.extend(reader.feed(part))
        assert len(reader._lines._pending) <= 254
    reader.finish()
    return rows


def _chunks(payload: bytes, size: int) -> list[bytes]:
    return [payload[index : index + size] for index in range(0, len(payload), size)]


def _invalid(payload: bytes) -> SourceRowInvalidError:
    with pytest.raises(SourceRowInvalidError) as raised:
        _parse(payload)
    error = raised.value
    assert type(error) is SourceRowInvalidError
    assert error.code == "source_row_invalid"
    assert isinstance(error, SourceLayoutDriftError)
    assert str(error) == error.safe_summary
    return error


def _zip(payload: bytes) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MEMBER, payload)
    return buffer.getvalue()


def _patch_crcs(payload: bytes, crc: int) -> bytes:
    eocd = payload.rfind(b"PK\x05\x06")
    central = struct.unpack_from("<I", payload, eocd + 16)[0]
    local = struct.unpack_from("<I", payload, central + 42)[0]
    raw = bytearray(payload)
    struct.pack_into("<I", raw, local + 14, crc)
    struct.pack_into("<I", raw, central + 16, crc)
    return bytes(raw)


def _physical_max_line() -> bytes:
    prefix = b'40,00000042,"000123","200012",130,'
    valor_length = 254 - len(prefix)
    valor = b"1." + (b"0" * (valor_length - 3)) + b"1"
    assert len(prefix) + len(valor) == 254
    line = prefix + valor + b"\r\n"
    assert len(line) == 256
    return line


def test_header_bytes_match_the_pr19_constant() -> None:
    assert historical._HEADER.decode("ascii") == HISTORICAL_SERIES_HEADER


def test_valid_header_and_rows() -> None:
    rows = _parse(_document(_row(), _row(saldo="133", valor="8.272e-05")))

    assert [row.line_number for row in rows] == [2, 3]
    assert rows[0].sector == "40"
    assert type(rows[0].sector) is str
    assert rows[0].idconcepto == "00000042"
    assert type(rows[0].idconcepto) is str
    assert rows[0].entidad == "000123"
    assert type(rows[0].entidad) is str
    assert rows[0].saldo == "130"
    assert type(rows[0].saldo) is str
    assert rows[0].periodo == SourcePeriod.parse("200012")
    assert rows[0].valor is not None
    assert rows[0].valor.raw == "1.0"
    assert rows[1].saldo == "133"
    assert rows[1].valor is not None
    assert rows[1].valor.raw == "8.272e-05"


def test_fixed_layout_keeps_the_exact_text_and_an_empty_value_is_missing() -> None:
    rows = _parse(
        _document(
            _fixed_row(valor="404155539381.00000"),
            _fixed_row(saldo="133", valor=""),
            _fixed_row(periodo="202610", valor="-0.00000"),
            _fixed_row(periodo="202610", saldo="133", valor="-1.50000"),
        )
    )

    assert [row.periodo.raw for row in rows] == ["200012", "200012", "202610", "202610"]
    assert rows[0].valor == SourceNumber("404155539381.00000", Decimal("404155539381"))
    assert rows[1].valor is None
    assert rows[2].valor is not None
    assert rows[2].valor.raw == "-0.00000"
    assert rows[2].valor.value.is_zero() and not rows[2].valor.value.is_signed()
    assert rows[3].valor == SourceNumber("-1.50000", Decimal("-1.5"))


def test_header_split_across_blocks() -> None:
    payload = _document(_row())
    rows = _parse_parts([payload[:11], payload[11:]])

    assert len(rows) == 1
    assert rows[0].line_number == 2


def test_crlf_split_across_blocks() -> None:
    payload = _document(_row())
    split = payload.index(b"\r\n")
    rows = _parse_parts([payload[: split + 1], payload[split + 1 :]])

    assert len(rows) == 1
    assert rows[0].line_number == 2
    assert rows[0].valor is not None
    assert rows[0].valor.raw == "1.0"


def test_data_row_split_across_blocks() -> None:
    payload = _document(_row(valor="62516525208.00001"))
    split = len(_HEADER_LINE) + 8
    rows = _parse_parts([payload[:split], payload[split:]])

    assert rows[0].line_number == 2
    assert rows[0].valor is not None
    assert rows[0].valor.raw == "62516525208.00001"
    assert rows[0].valor.value == Decimal("62516525208.00001")


def test_multiple_rows_in_one_block_and_final_crlf() -> None:
    payload = _document(_row(saldo="130"), _row(saldo="133", valor="0.0"))
    assert payload.endswith(b"\r\n")
    rows = _parse(payload)

    assert [row.line_number for row in rows] == [2, 3]
    assert [row.saldo for row in rows] == ["130", "133"]
    assert rows[1].valor is not None
    assert rows[1].valor.raw == "0.0"


@pytest.mark.parametrize("size", [1, 2, 3, 7])
def test_arbitrary_chunks_preserve_rows_and_line_numbers(size: int) -> None:
    payload = _document(_row(valor="1.01"), _row(saldo="133", valor="-0.5"))
    rows = _parse_parts(_chunks(payload, size))

    assert [row.line_number for row in rows] == [2, 3]
    assert rows[0].valor is not None and rows[0].valor.raw == "1.01"
    assert rows[1].valor is not None and rows[1].valor.raw == "-0.5"


def test_missing_final_crlf_fails() -> None:
    payload = _document(_row())
    assert payload.endswith(b"\r\n")
    error = _invalid(payload[:-2])

    assert "missing_final_crlf" in error.safe_summary


def test_bare_lf_fails() -> None:
    error = _invalid(_document(_row()).replace(b"\r\n", b"\n"))

    assert "bare_lf" in error.safe_summary


def test_lone_cr_at_end_of_stream_fails() -> None:
    payload = _document(_row())
    assert payload.endswith(b"\r\n")
    error = _invalid(payload[:-1])

    assert "bare_cr" in error.safe_summary


def test_bare_cr_split_across_blocks_fails() -> None:
    reader = HistoricalSeriesReader()
    with pytest.raises(SourceRowInvalidError) as raised:
        list(reader.feed(_HEADER_LINE[:-1]))
        list(reader.feed(b"x"))

    assert "bare_cr" in raised.value.safe_summary
    assert raised.value.code == "source_row_invalid"


def test_blank_physical_line_fails() -> None:
    error = _invalid(_HEADER_LINE + b"\r\n" + _row())

    assert "line 2" in error.safe_summary
    assert "blank_line" in error.safe_summary


def test_exact_256_byte_line_is_accepted_from_single_bytes() -> None:
    payload = _HEADER_LINE + _physical_max_line()
    rows = _parse_parts(_chunks(payload, 1))

    assert len(rows) == 1
    assert rows[0].line_number == 2
    assert rows[0].valor is not None
    assert rows[0].valor.raw.startswith("1.")
    assert rows[0].valor.value == Decimal(rows[0].valor.raw)
    assert len(rows[0].valor.raw) + len(b'40,00000042,"000123","200012",130,') == 254


def test_257_byte_line_fails_without_growing_the_buffer() -> None:
    payload = _HEADER_LINE + (b"A" * 255) + b"\r\n"
    assert len(b"A" * 255) + 2 == 257
    reader = HistoricalSeriesReader()
    with pytest.raises(SourceRowInvalidError) as raised:
        for part in _chunks(payload, 1):
            list(reader.feed(part))
            assert len(reader._lines._pending) <= 254

    assert len(reader._lines._pending) <= 254
    assert "overlong_line" in raised.value.safe_summary
    assert "line 2" in raised.value.safe_summary


def test_nul_fails() -> None:
    payload = _HEADER_LINE[:4] + b"\x00" + _HEADER_LINE[4:]
    error = _invalid(payload)

    assert "nul" in error.safe_summary
    assert "line 1" in error.safe_summary


def test_non_ascii_historical_byte_fails() -> None:
    payload = _HEADER_LINE[:6] + b"\xff" + _HEADER_LINE[6:]
    error = _invalid(payload)

    assert "non_ascii" in error.safe_summary


def test_bom_fails() -> None:
    error = _invalid(b"\xef\xbb\xbf" + _HEADER_LINE + _row())

    assert "non_ascii" in error.safe_summary
    assert "line 1" in error.safe_summary


def test_wrong_header_is_layout_drift() -> None:
    wrong = HISTORICAL_SERIES_HEADER.replace("valor", "value").encode("ascii") + b"\r\n"
    with pytest.raises(SourceLayoutDriftError) as raised:
        _parse(wrong + _row())

    assert type(raised.value) is SourceLayoutDriftError
    assert not isinstance(raised.value, SourceRowInvalidError)
    assert raised.value.code == "source_layout_drift"
    assert "value" not in raised.value.safe_summary


def test_wrong_header_with_space_inside_column_name_is_layout_drift() -> None:
    wrong = HISTORICAL_SERIES_HEADER.replace("sector", "sec tor").encode("ascii") + b"\r\n"
    with pytest.raises(SourceLayoutDriftError) as raised:
        _parse(wrong + _row())

    assert type(raised.value) is SourceLayoutDriftError
    assert not isinstance(raised.value, SourceRowInvalidError)
    assert raised.value.code == "source_layout_drift"


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (_document(_row(valor="1.0,9")), "extra_column"),
        (_document(b'40,00000042,"000123","200012",130\r\n'), "missing_column"),
        (_document(b'"40",00000042,"000123","200012",130,1.0\r\n'), "quoting"),
        (_document(b'40,"00000042","000123","200012",130,1.0\r\n'), "quoting"),
        (_document(b'40,00000042,000123,"200012",130,1.0\r\n'), "quoting"),
        (_document(_row(), b'40,00000042,"000123",200012,130,1.0\r\n'), "quoting"),
        (_document(_row(valor="1.00000")), "valor"),
        (_document(_row(valor="-0.00000")), "valor"),
        (_document(_fixed_row(), _row()), "periodo"),
        (_document(_fixed_row(valor="1.0")), "valor"),
        (_document(_fixed_row(valor="1.000000")), "valor"),
        (_document(_fixed_row(valor="1.0000")), "valor"),
        (_document(_fixed_row(valor="+1.00000")), "valor"),
        (_document(_fixed_row(valor="8.272e-05")), "valor"),
        (_document(_fixed_row(valor="01.00000")), "valor"),
        (_document(_fixed_row(valor='""')), "quoted_value"),
        (_document(_fixed_row(valor="1.00000,")), "trailing_delimiter"),
        (_document(_fixed_row(valor="1.00000,9")), "extra_column"),
        (_document(b'40,00000042,"000123","200012","130",1.0\r\n'), "quoting"),
        (_document(_row(valor='"1.0"')), "quoted_value"),
        (_document(_row(valor="1.0,")), "trailing_delimiter"),
        (_document(b'40,00000042,"000123","200012",130,\r\n'), "trailing_delimiter"),
        (_document(b' 40,00000042,"000123","200012",130,1.0\r\n'), "whitespace"),
        (_document(_row(valor="1.0 ")), "whitespace"),
        (_document(_row(saldo="999", valor="62516525208.00001")), "unknown_saldo"),
        (_document(_row(valor="-0.0")), "negative_zero"),
        (_document(b'41,00000042,"000123","200012",130,1.0\r\n'), "sector"),
        (_document(b'40,0000042,"000123","200012",130,1.0\r\n'), "idconcepto"),
        (_document(b'40,000000042,"000123","200012",130,1.0\r\n'), "idconcepto"),
        (_document(b'40,0000004a,"000123","200012",130,1.0\r\n'), "idconcepto"),
        (_document(b'40,00000042,"0001234","200012",130,1.0\r\n'), "entidad"),
        (_document(b'40,00000042,"","200012",130,1.0\r\n'), "entidad"),
        (_document(b'40,00000042,"00012a","200012",130,1.0\r\n'), "entidad"),
        (_document(b'40,00000042,"000123","202613",130,1.0\r\n'), "periodo"),
    ],
)
def test_row_syntax_failures_do_not_echo_values(payload: bytes, reason: str) -> None:
    error = _invalid(payload)

    assert reason in error.safe_summary
    assert "62516525208" not in error.safe_summary
    assert "-0.0" not in error.safe_summary
    assert "1.0" not in error.safe_summary


@pytest.mark.parametrize(("raw", "year", "month"), _ACCEPTED_PERIODS)
def test_source_period_accepts_grammar_boundaries(raw: str, year: int, month: int) -> None:
    period = SourcePeriod.parse(raw)

    assert period.raw == raw
    assert period.year == year
    assert period.month == month
    assert type(period.year) is int
    assert type(period.month) is int
    assert period == SourcePeriod(raw, year, month)
    assert hash(period) == hash(SourcePeriod.parse(raw))


@pytest.mark.parametrize("raw", _REJECTED_PERIODS)
def test_source_period_rejects_invalid_tokens(raw: str) -> None:
    with pytest.raises(ValueError) as raised:
        SourcePeriod.parse(raw)

    assert raw not in str(raised.value)


def test_source_period_has_no_ordering() -> None:
    earlier = SourcePeriod.parse("100001")
    later = SourcePeriod.parse("999912")
    with pytest.raises(TypeError):
        operator.lt(earlier, later)


def test_source_period_rejects_inconsistent_fields_and_non_strings() -> None:
    with pytest.raises(ValueError):
        SourcePeriod("200012", 2000, 11)
    with pytest.raises(ValueError):
        SourcePeriod.parse("")
    with pytest.raises(TypeError):
        SourcePeriod.parse(None)  # type: ignore[arg-type]


@pytest.mark.parametrize("token", _ACCEPTED_NUMBERS)
def test_source_number_preserves_raw_and_exact_decimal(token: str) -> None:
    number = SourceNumber.parse(token)

    assert number.raw == token
    assert type(number.value) is Decimal
    assert number.value == Decimal(token)
    assert number.value.as_tuple() == Decimal(token).as_tuple()
    assert number == SourceNumber(token, Decimal(token))


def test_source_number_rejects_inconsistent_value() -> None:
    with pytest.raises(ValueError):
        SourceNumber("1.0", Decimal("2.0"))


@pytest.mark.parametrize("token", _REJECTED_NUMBERS)
def test_source_number_rejects_invalid_tokens(token: str) -> None:
    with pytest.raises(ValueError) as raised:
        SourceNumber.parse(token)

    assert token not in str(raised.value)


def test_scientific_and_decimal_forms_keep_distinct_raw_tokens() -> None:
    scientific = SourceNumber.parse("1e-05")
    decimal = SourceNumber.parse("0.00001")

    assert scientific.raw == "1e-05"
    assert scientific.value == decimal.value
    assert scientific != decimal


def test_decimal_context_does_not_round_source_numbers() -> None:
    previous = getcontext().prec
    try:
        getcontext().prec = 1
        number = SourceNumber.parse("62516525208.00001")
        assert number.raw == "62516525208.00001"
        assert number.value == Decimal("62516525208.00001")
    finally:
        getcontext().prec = previous


def test_negative_zero_cannot_be_constructed() -> None:
    with pytest.raises(ValueError):
        SourceNumber("-0.0", Decimal("-0.0"))
    with pytest.raises(ValueError):
        SourceNumber("0.0", Decimal("-0.0"))


def test_historical_row_and_period_field_sets_are_frozen() -> None:
    assert tuple(field.name for field in fields(HistoricalSeriesRow)) == (
        "line_number",
        "sector",
        "idconcepto",
        "entidad",
        "periodo",
        "saldo",
        "valor",
    )
    assert tuple(field.name for field in fields(SourcePeriod)) == ("raw", "year", "month")


def test_quoted_empty_valor_is_retained_and_identity_excludes_valor() -> None:
    rows = _parse(
        _document(
            _row(saldo="130", valor='""'),
            _row(saldo="130", valor="1.0"),
            _row(saldo="133", valor="1.0"),
        )
    )

    assert len(rows) == 3
    assert rows[0].valor is None
    assert rows[0].line_number == 2
    assert rows[1].line_number == 3
    assert rows[2].line_number == 4
    assert rows[0].source_identity == rows[1].source_identity
    assert rows[0].source_identity == ("40", "00000042", "000123", "200012", "130")
    assert rows[2].source_identity == ("40", "00000042", "000123", "200012", "133")
    assert rows[0].source_identity != rows[2].source_identity
    assert rows[0].source_identity[-1] == "130"
    assert rows[2].source_identity[-1] == "133"
    assert "1.0" not in rows[0].source_identity
    assert not hasattr(rows[0], "reporting_scope")
    assert not hasattr(rows[0], "period_end")
    assert not hasattr(rows[0], "institution_id")


def test_entidad_width_stays_a_string() -> None:
    row = _parse(_document(_row(entidad="5")))[0]

    assert row.entidad == "5"
    assert type(row.entidad) is str


def test_zero_valor_is_a_source_number() -> None:
    row = _parse(_document(_row(valor="0.0")))[0]

    assert row.valor is not None
    assert row.valor.raw == "0.0"
    assert row.valor.value == Decimal("0.0")
    assert row.valor.value.is_zero()
    assert not row.valor.value.is_signed()


def test_provisional_zip_scanner_is_internal() -> None:
    assert not hasattr(historical, "scan_historical_series")
    assert callable(historical._scan_historical_series)
    assert not hasattr(ingestion, "scan_historical_series")
    assert not hasattr(ingestion, "_scan_historical_series")


def test_internal_scan_returns_only_after_the_zip_stream_succeeds() -> None:
    """The internal consumer may see rows only as provisional scratch state."""
    payload = _document(_row(valor="1.01"), _row(saldo="133", valor='""'))
    observed: list[HistoricalSeriesRow] = []
    with open_zip_member_stream(_zip(payload), member_name=MEMBER) as stream:

        def observe(row: HistoricalSeriesRow) -> None:
            assert stream.result is None
            observed.append(row)

        scan = _scan_historical_series(stream, on_row=observe)
        result = stream.result

    assert result is not None
    assert scan.stream_result == result
    assert scan.data_row_count == 2
    assert [row.line_number for row in observed] == [2, 3]
    assert observed[1].valor is None
    assert not hasattr(scan, "rows")


def test_late_crc_reaches_internal_consumer_without_a_scan() -> None:
    """Rows seen before a late CRC failure are provisional internal observations.

    They are not an artifact result. The internal scanner returns no
    ``HistoricalSeriesScan``, and ``stream.result`` stays ``None``.
    """
    payload = _document(_row(valor="62516525208.00001"))
    archive = _patch_crcs(_zip(payload), (zlib.crc32(payload) + 1) & 0xFFFFFFFF)
    provisional: list[HistoricalSeriesRow] = []
    returned = None
    with open_zip_member_stream(archive, member_name=MEMBER) as stream:
        with pytest.raises(ArtifactMemberIntegrityError) as raised:
            returned = _scan_historical_series(stream, on_row=provisional.append)
        assert stream.result is None

    assert returned is None
    assert len(provisional) == 1
    assert provisional[0].valor is not None
    assert provisional[0].valor.raw == "62516525208.00001"
    assert "62516525208.00001" not in raised.value.safe_summary
    assert raised.value.code == "artifact_member_integrity_failed"


def test_missing_final_crlf_inside_a_valid_zip_does_not_return_a_scan() -> None:
    payload = _document(_row())[:-2]
    returned = None
    with open_zip_member_stream(_zip(payload), member_name=MEMBER) as stream:
        with pytest.raises(SourceRowInvalidError) as raised:
            returned = _scan_historical_series(stream, on_row=lambda _row: None)
        result = stream.result

    assert returned is None
    assert result is not None
    assert "missing_final_crlf" in raised.value.safe_summary


def test_row_failure_inside_a_zip_does_not_return_a_scan() -> None:
    returned = None
    with open_zip_member_stream(_zip(_document(_row(saldo="999"))), member_name=MEMBER) as stream:
        with pytest.raises(SourceRowInvalidError):
            returned = _scan_historical_series(stream, on_row=lambda _row: None)
        assert stream.result is None

    assert returned is None


def test_empty_zip_member_is_layout_drift_not_row_invalid() -> None:
    returned = None
    with open_zip_member_stream(_zip(b""), member_name=MEMBER) as stream:
        with pytest.raises(SourceLayoutDriftError) as raised:
            returned = _scan_historical_series(stream, on_row=lambda _row: None)
        assert stream.result is not None

    assert returned is None
    assert type(raised.value) is SourceLayoutDriftError
    assert not isinstance(raised.value, SourceRowInvalidError)
    assert raised.value.code == "source_layout_drift"


def test_internal_consumer_exception_propagates_unchanged() -> None:
    class ApplicationFailure(RuntimeError):
        pass

    def consume(_row: HistoricalSeriesRow) -> None:
        raise ApplicationFailure("scratch failed")

    with open_zip_member_stream(_zip(_document(_row())), member_name=MEMBER) as stream:
        with pytest.raises(ApplicationFailure, match="scratch failed") as raised:
            _scan_historical_series(stream, consume)
        assert stream.result is None

    assert type(raised.value) is ApplicationFailure


def test_production_parser_does_not_accumulate_or_normalize() -> None:
    source = _MODULE_PATH.read_text(encoding="utf-8")

    assert "b''.join" not in source
    assert 'b"".join' not in source
    assert re.search(r"\bfloat\b", source) is None
    assert "quantize(" not in source
    assert "round(" not in source
    assert "create_decimal(" not in source
    assert re.search(r"^\s*(?:import|from)\s+csv\b", source, re.MULTILINE) is None
    for literal in (
        "040012",
        "040072",
        "040127",
        "040058",
        "40100185",
        "40100085",
        "40100013",
        "202604",
        "202605",
        "202606",
    ):
        assert literal not in source
