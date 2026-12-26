from __future__ import annotations

import csv
import io
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.cnbv_sofipo import (
    SofipoSourceError,
    _GuardedReader,
    _parse_definition_fields,
    comparable_company_name,
    parse_sofipo_capital,
    parse_sofipo_series,
)

runner = CliRunner()

ASSETS = "100000000000"
LIABILITIES = "200000000000"
EQUITY = "400000000000"
NET_INCOME = "2700420"
DEPOSITS = "210000000000"
PERFORMING = "130000000000"
PAST_DUE = "135000000000"
RESERVES = "139000000000"


def _identity_records(
    code: str, period: str, assets: str, liab: str, equity: str, income: str
) -> list[tuple[str, str, str, str | None]]:
    return [
        (ASSETS, period, code, assets),
        (LIABILITIES, period, code, liab),
        (EQUITY, period, code, equity),
        (NET_INCOME, period, code, income),
    ]


def _make_workbook(
    companies: dict[str, str],
    records: list[tuple[str, str, str, str | None]],
) -> bytes:
    concepts: list[str] = []
    periods: list[str] = []
    institutions: list[str] = []
    for concept, period, institution, _value in records:
        if concept not in concepts:
            concepts.append(concept)
        if period not in periods:
            periods.append(period)
        if institution not in institutions:
            institutions.append(institution)
    concept_index = {value: index for index, value in enumerate(concepts)}
    period_index = {value: index for index, value in enumerate(periods)}
    institution_index = {value: index for index, value in enumerate(institutions)}

    def shared(values: list[str], tag: str) -> str:
        items = "".join(f'<{tag} v="{value}"/>' for value in values)
        return f"<sharedItems>{items}</sharedItems>"

    definition = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<pivotCacheDefinition xmlns="http://schemas.openxmlformats.org/'
        'spreadsheetml/2006/main"><cacheFields count="4">'
        '<cacheField name="cve_concepto" numFmtId="0">'
        f"{shared(concepts, 'n')}</cacheField>"
        '<cacheField name="cve_periodo" numFmtId="0">'
        f"{shared(periods, 'n')}</cacheField>"
        '<cacheField name="cve_institucion" numFmtId="0">'
        f"{shared(institutions, 's')}</cacheField>"
        '<cacheField name="valor" numFmtId="0"><sharedItems/></cacheField>'
        "</cacheFields></pivotCacheDefinition>"
    )
    record_parts = []
    for concept, period, institution, value in records:
        value_xml = "<m/>" if value is None else f'<n v="{value}"/>'
        record_parts.append(
            f'<r><x v="{concept_index[concept]}"/>'
            f'<x v="{period_index[period]}"/>'
            f'<x v="{institution_index[institution]}"/>{value_xml}</r>'
        )
    records_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<pivotCacheRecords xmlns="http://schemas.openxmlformats.org/'
        f'spreadsheetml/2006/main" count="{len(records)}">'
        + "".join(record_parts)
        + "</pivotCacheRecords>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Cat" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
        'worksheet" Target="worksheets/sheet1.xml"/></Relationships>'
    )

    def escape(text: str) -> str:
        return (
            text.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace('"', "&quot;")
        )

    rows_xml = [
        '<row r="2">'
        '<c r="B2" t="inlineStr"><is><t>Consecutivo</t></is></c>'
        '<c r="C2" t="inlineStr"><is><t>Clave CASFIM</t></is></c>'
        '<c r="D2" t="inlineStr"><is><t>Nombre</t></is></c></row>'
    ]
    for offset, (code, name) in enumerate(companies.items(), start=3):
        numeric = str(int(code[1:]))
        rows_xml.append(
            f'<row r="{offset}">'
            f'<c r="B{offset}"><v>{offset - 2}</v></c>'
            f'<c r="C{offset}"><v>{numeric}</v></c>'
            f'<c r="D{offset}" t="inlineStr"><is><t>{escape(name)}</t></is></c>'
            f'<c r="E{offset}" t="str"><v>{code}</v></c></row>'
        )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{''.join(rows_xml)}</sheetData></worksheet>"
    )
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
        archive.writestr(
            "xl/pivotCache/pivotCacheDefinition1.xml", definition
        )
        archive.writestr("xl/pivotCache/pivotCacheRecords1.xml", records_xml)
    return buffer.getvalue()


def _pdf_escape(text: str) -> bytes:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode(
        "latin-1"
    )


def _make_capital_pdf(
    month_line: str,
    rows: list[list[str]],
    *,
    column_count: int = 7,
    separated: set[tuple[int, int]] | None = None,
    draw_lines: bool = True,
) -> bytes:
    separated_cells = separated or set()
    if column_count == 8:
        bounds = [56.0, 88.0, 150.0, 235.0, 305.0, 375.0, 445.0, 500.0, 555.0]
    elif column_count == 7:
        bounds = [56.0, 88.0, 235.0, 305.0, 375.0, 445.0, 500.0, 555.0]
    else:
        bounds = [56.0, 88.0, 235.0, 305.0, 375.0, 445.0, 555.0]
    commands: list[bytes] = []
    commands.append(b"BT /F1 9 Tf 50 730 Td (" + _pdf_escape(month_line) + b") Tj ET")
    table_top = 700.0
    table_bottom = table_top - 14.0 * (len(rows) + 2)
    if draw_lines:
        for x in bounds:
            commands.append(
                f"{x:.1f} {table_bottom:.1f} m {x:.1f} {table_top:.1f} l S".encode()
            )
    y = table_top - 14.0
    for row_index, cells in enumerate(rows):
        for col_index, text in enumerate(cells):
            if not text:
                continue
            x = bounds[col_index] + 2.0
            if (row_index, col_index) in separated_cells:
                for offset, character in enumerate(text):
                    char_x = x + offset * 3.2
                    commands.append(
                        f"BT /F1 6 Tf 1 0 0 1 {char_x:.1f} {y:.1f} Tm "
                        f"({_pdf_escape(character).decode('latin-1')}) Tj ET".encode(
                            "latin-1"
                        )
                    )
            else:
                commands.append(
                    f"BT /F1 6 Tf 1 0 0 1 {x:.1f} {y:.1f} Tm (".encode()
                    + _pdf_escape(text)
                    + b") Tj ET"
                )
        y -= 14.0
    content = b"\n".join(commands)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode())
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n"
        f"{xref_offset}\n%%EOF\n".encode()
    )
    return bytes(output)


def _capital_pdf_7(rows: list[list[str]], *, month: str = "202201") -> bytes:
    month_word = {
        "202201": "ENERO",
        "202202": "FEBRERO",
        "202203": "MARZO",
        "202211": "NOVIEMBRE",
    }[month]
    month_number = {"202201": "31", "202202": "28", "202203": "31", "202211": "30"}[month]
    return _make_capital_pdf(
        f"CIFRAS AL {month_number} DE {month_word} DE {month[:4]} **/",
        rows,
        column_count=7,
    )


def _failure_codes(result: object) -> list[str]:
    return [item.code for item in result.failed_checks]  # type: ignore[attr-defined]


def test_series_identity_ok_failed_and_binary_numbers() -> None:
    companies = {"027001": "Alfa", "027002": "Beta", "027003": "Gamma"}
    records = [
        *_identity_records("027001", "202201", "100.00", "60.00", "30.00", "10.00"),
        (DEPOSITS, "202201", "027001", "589784736.71000004"),
        *_identity_records("027002", "202201", "180.00", "60.00", "30.00", "10.00"),
    ]
    result = parse_sofipo_series(_make_workbook(companies, records), "SH_Sofipos.xlsm")
    good = {item.company_code for item in result.values}
    assert good == {"027001"}
    deposits = [item for item in result.values if item.concept == "traditional_deposits"]
    assert deposits[0].value == Decimal("589784736.71")
    assert [(item.code, item.name) for item in result.companies] == [
        ("027001", "Alfa"),
        ("027002", "Beta"),
        ("027003", "Gamma"),
    ]
    assert _failure_codes(result) == ["accounting_identity_failed"]


def test_series_duplicate_conflict_and_blank_are_not_values() -> None:
    companies = {"027001": "Alfa"}
    records = [
        *_identity_records("027001", "202201", "100", "60", "30", "10"),
        (DEPOSITS, "202201", "027001", "50"),
        (DEPOSITS, "202201", "027001", "60"),
        (PERFORMING, "202201", "027001", None),
    ]
    result = parse_sofipo_series(_make_workbook(companies, records), "SH_Sofipos.xlsm")
    concepts = [item.concept for item in result.values]
    assert "traditional_deposits" not in concepts
    assert "performing_loans" not in concepts
    assert "total_assets" in concepts
    assert _failure_codes(result) == ["duplicate_key_conflict", "blank_value"]


def test_series_blank_identity_value_is_not_zero() -> None:
    companies = {"027001": "Alfa"}
    records = [
        (ASSETS, "202201", "027001", None),
        (LIABILITIES, "202201", "027001", "60"),
        (EQUITY, "202201", "027001", "30"),
        (NET_INCOME, "202201", "027001", "10"),
    ]
    result = parse_sofipo_series(_make_workbook(companies, records), "SH_Sofipos.xlsm")
    assert result.values == ()
    assert _failure_codes(result) == [
        "blank_value",
        "accounting_identity_incomplete",
    ]


def test_series_unknown_institution_codes_are_ignored_or_listed() -> None:
    companies = {"027001": "Alfa"}
    records = [
        (ASSETS, "202201", "50", "1"),
        (ASSETS, "202201", "027999", "1"),
        (ASSETS, "202201", "039999", "1"),
        (ASSETS, "202201", "027099", "1"),
        *_identity_records("027001", "202201", "100", "60", "30", "10"),
    ]
    result = parse_sofipo_series(_make_workbook(companies, records), "SH_Sofipos.xlsm")
    assert {item.company_code for item in result.values} == {"027001"}
    assert _failure_codes(result) == ["unknown_company_code"]
    assert result.failed_checks[0].company_code == "027099"


def test_series_first_period_filter_and_errors() -> None:
    companies = {"027001": "Alfa"}
    records = [
        *_identity_records("027001", "202112", "100", "60", "30", "10"),
        *_identity_records("027001", "202201", "100", "60", "30", "10"),
    ]
    workbook = _make_workbook(companies, records)
    result = parse_sofipo_series(workbook, "SH_Sofipos.xlsm")
    assert {item.period for item in result.values} == {"202201"}
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_series(b"", "SH_Sofipos.xlsm")
    assert exc.value.code == "empty"
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_series(b"not a zip", "SH_Sofipos.xlsm")
    assert exc.value.code == "file_not_recognized"
    with pytest.raises(ValueError):
        parse_sofipo_series(
            _make_workbook(companies, records), "SH_Sofipos.xlsm", first_period="2022"
        )


def test_series_missing_pivot_member_is_file_not_recognized() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", "<workbook/>")
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_series(buffer.getvalue(), "SH_Sofipos.xlsm")
    assert exc.value.code == "file_not_recognized"


def _capital_rows_basic() -> list[list[str]]:
    return [
        ["2000", "027001", "Alfa", "1,000", "500", "200%", "1", "FINE"],
        ["027002", "Beta", "5,011,023", "100", "5,011,023%", "1", "FINE"],
        ["027003", "Gamma", "-250", "100", "-250%", "2", "FINE"],
        [
            "027004",
            "Delta",
            "100",
            "n.d.",
            "n.d.",
            "n.d.",
            "FINE",
        ],
        ["027005", "Epsilon", "900", "500", "400%", "1", "FINE"],
        ["1", "027006", "Zeta", "500", "250", "200%", "1", "FINE"],
    ]


def test_capital_verified_not_available_not_verified_and_totals() -> None:
    pdf = _make_capital_pdf(
        "CIFRAS AL 31 DE ENERO DE 2022 **/",
        [
            ["100", "027001", "Alfa", "1,000", "500", "200%", "1", "FINE"],
            ["200", "027002", "Beta", "5,011,023", "100", "5,011,023%", "1", "FINE"],
            ["300", "027003", "Gamma", "-250", "100", "-250%", "2", "FINE"],
            ["400", "027004", "Delta", "100", "0", "0%", "0", "FINE"],
            ["500", "027005", "Epsilon", "100", "n.d.", "n.d.", "n.d.", "FINE"],
            ["600", "027006", "Zeta", "900", "500", "400%", "1", "FINE"],
            ["", "", "Total SOFIPOS", "5,012,873", "700", "716,131.86%", "", ""],
        ],
        column_count=8,
    )
    result = parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202201.pdf")
    statuses = {row.code: row.status for row in result.rows}
    assert statuses == {
        "027001": "verified",
        "027002": "verified",
        "027003": "verified",
        "027004": "not_available",
        "027005": "not_available",
        "027006": "not_verified",
    }
    by_code = {row.code: row for row in result.rows}
    assert by_code["027001"].net_capital == Decimal("1000")
    assert by_code["027002"].nicap_percent == Decimal("5011023")
    assert by_code["027003"].net_capital == Decimal("-250")
    assert by_code["027004"].reason == "requirement=0"
    assert by_code["027005"].reason == "requirement=n.d.;nicap=n.d."
    assert by_code["027006"].net_capital is None
    assert by_code["027001"].locator == 1
    assert result.total_check.printed_net_capital == Decimal("5012873")
    assert result.total_check.net_capital_difference == Decimal("0")
    assert result.total_check.passed is False
    assert _failure_codes(result) == ["total_requirement_difference"]


def test_capital_7_columns_separated_and_wrong_row_crossed() -> None:
    rows = [
        ["027001", "Alfa", "1 2 2 , 4 7 8", "1 0 0 , 0 0 0", "1 2 2 . 4 7 8 %", "1", "FINE"],
        ["027002", "Beta", "900", "500", "400%", "1", "FINE"],
        ["", "Total SOFIPOS", "123,378", "101,000", "123.86%", "", ""],
    ]
    pdf = _make_capital_pdf(
        "Cifras al 31 de enero de 2022",
        rows,
        column_count=7,
        separated={(0, 0), (0, 1), (0, 2), (0, 3), (0, 4)},
    )
    result = parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202201.pdf")
    assert result.period == "202201"
    verified = [row for row in result.rows if row.status == "verified"]
    assert [row.code for row in verified] == ["027001"]
    assert verified[0].printed_name == "Alfa"
    assert verified[0].net_capital == Decimal("122478")
    failed = [row for row in result.rows if row.code == "027002"]
    assert failed[0].status == "not_verified"
    assert failed[0].reason == "nicap_row_check_failed"
    assert failed[0].net_capital is None
    assert result.total_check.net_capital_difference == Decimal(0)
    assert result.total_check.requirement_difference == Decimal(-500)


def test_capital_columns_from_positioned_text_without_ruling_lines() -> None:
    rows = [
        ["027001", "Alfa", "1000", "500", "200%", "1", "FINE"],
        ["027002", "Beta", "100", "0", "0%", "0", "FINE"],
        ["", "Total SOFIPOS", "1000", "500", "200%", "", ""],
    ]
    pdf = _make_capital_pdf(
        "CIFRAS AL 31 DE ENERO DE 2022 **/", rows, column_count=7, draw_lines=False
    )
    result = parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202201.pdf")
    assert [row.status for row in result.rows] == ["verified", "not_available"]
    assert result.rows[0].printed_name == "Alfa"


def test_capital_month_without_space_before_de_and_final_period() -> None:
    pdf = _make_capital_pdf(
        "CIFRAS AL 30 DE NOVIEMBREDE 2022. **/",
        [["027001", "Alfa", "1000", "500", "200%", "1", "FINE"],
         ["", "Total SOFIPOS", "1000", "500", "200%", "", ""]],
        column_count=7,
    )
    result = parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202211.pdf")
    assert result.period == "202211"


def test_capital_unknown_line_with_company_code_is_not_dropped() -> None:
    rows = [
        ["1", "027001", "Alfa", "1000", "500", "200%", "1", "FINE"],
        ["2", "x", "027009", "1000", "500", "200%", "1", "FINE"],
        ["", "", "Total SOFIPOS", "1000", "500", "200%", "", ""],
    ]
    pdf = _make_capital_pdf(
        "CIFRAS AL 31 DE ENERO DE 2022 **/", rows, column_count=8
    )
    result = parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202201.pdf")
    rows_by_code = {row.code: row for row in result.rows}
    assert set(rows_by_code) == {"027001", "027009"}
    assert rows_by_code["027009"].status == "not_verified"
    assert rows_by_code["027009"].reason == "unrecognized_row_layout"


def test_capital_month_mismatch_and_errors() -> None:
    pdf = _make_capital_pdf(
        "CIFRAS AL 31 DE MARZO DE 2022 **/",
        [["027001", "Alfa", "1000", "500", "200%", "1", "FINE"]],
        column_count=7,
    )
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202201.pdf")
    assert exc.value.code == "period_mismatch"
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_capital(b"", "ICAP_SOFIPOS_202201.pdf")
    assert exc.value.code == "empty"
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_capital(b"not a pdf", "ICAP_SOFIPOS_202201.pdf")
    assert exc.value.code == "file_not_recognized"
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_capital(pdf, "other.pdf")
    assert exc.value.code == "file_not_recognized"


def test_capital_table_not_readable_without_columns() -> None:
    content = (
        b"BT /F1 9 Tf 50 730 Td (CIFRAS AL 31 DE ENERO DE 2022 **/) Tj ET"
    )
    pdf = _make_single_stream_pdf(content)
    with pytest.raises(SofipoSourceError) as exc:
        parse_sofipo_capital(pdf, "ICAP_SOFIPOS_202201.pdf")
    assert exc.value.code == "table_not_readable"


def _make_single_stream_pdf(content: bytes) -> bytes:
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>"
        ),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, body in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode())
        output.extend(body)
        output.extend(b"\nendobj\n")
    xref = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode())
    output.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(output)


def test_cli_writes_csvs_refuses_overwrite_and_keeps_partial_results(tmp_path: Path) -> None:
    files = tmp_path / "files"
    files.mkdir()
    companies = {"027001": "Alfa", "027002": "Beta"}
    records = [
        *_identity_records("027001", "202201", "100", "60", "30", "10"),
        (DEPOSITS, "202201", "027001", "50"),
        *_identity_records("027002", "202201", "280", "100", "60", "40"),
    ]
    (files / "SH_Sofipos.xlsm").write_bytes(_make_workbook(companies, records))
    pdf_rows = [
        ["027001", "Alfa", "1000", "500", "200%", "1", "FINE"],
        ["027002", "Beta", "900", "500", "400%", "1", "FINE"],
        ["", "Total SOFIPOS", "1000", "500", "200%", "", ""],
    ]
    pdf = _capital_pdf_7(pdf_rows)
    (files / "ICAP_SOFIPOS_202201.pdf").write_bytes(pdf)
    output = tmp_path / "out"
    result = runner.invoke(
        cli.app,
        ["read-cnbv-sofipo", "--files", str(files), "--output-dir", str(output)],
    )
    assert result.exit_code == 0
    series_text = (output / "sofipo_series.csv").read_text(encoding="utf-8")
    series_rows = list(csv.DictReader(io.StringIO(series_text)))
    assert list(series_rows[0]) == [
        "period",
        "company_code",
        "company_name",
        "concept",
        "value_mxn",
        "source_file",
        "sha256",
        "locator",
    ]
    assert len(series_rows) == 5
    assert {row["company_code"] for row in series_rows} == {"027001"}
    assert series_rows[0]["source_file"] == "SH_Sofipos.xlsm"
    assert len(series_rows[0]["sha256"]) == 64
    capital_text = (output / "sofipo_capital.csv").read_text(encoding="utf-8")
    capital_rows = list(csv.DictReader(io.StringIO(capital_text)))
    assert list(capital_rows[0]) == [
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
    assert [row["status"] for row in capital_rows] == ["verified", "not_verified"]
    assert capital_rows[0]["net_capital"] == "1000"
    assert capital_rows[1]["net_capital"] == ""
    assert capital_rows[1]["reason"] == "nicap_row_check_failed"
    before = (output / "sofipo_series.csv").read_text(encoding="utf-8")
    refused = runner.invoke(
        cli.app,
        ["read-cnbv-sofipo", "--files", str(files), "--output-dir", str(output)],
    )
    assert refused.exit_code == 1
    assert (output / "sofipo_series.csv").read_text(encoding="utf-8") == before
    forced = runner.invoke(
        cli.app,
        [
            "read-cnbv-sofipo",
            "--files",
            str(files),
            "--output-dir",
            str(output),
            "--force",
        ],
    )
    assert forced.exit_code == 0
    (files / "ICAP_SOFIPOS_202202.pdf").write_bytes(b"broken")
    output2 = tmp_path / "out2"
    partial = runner.invoke(
        cli.app,
        ["read-cnbv-sofipo", "--files", str(files), "--output-dir", str(output2)],
    )
    assert partial.exit_code == 1
    assert (output2 / "sofipo_series.csv").exists()
    partial_capital = list(
        csv.DictReader(
            io.StringIO((output2 / "sofipo_capital.csv").read_text(encoding="utf-8"))
        )
    )
    assert len(partial_capital) == 2


@pytest.mark.parametrize(
    ("cells", "reason"),
    [
        (["0270093/", "Beta", "1000", "500", "200%", "1", "FINE"], "unrecognized_company_code"),
        (["027009", "Beta", "1000", "500", "", "1", "FINE"], "unreadable_value"),
    ],
    ids=["code with a footnote mark", "empty value"],
)
def test_capital_reading_failures_are_reported(cells: list[str], reason: str) -> None:
    rows = [
        ["027001", "Alfa", "1000", "500", "200%", "1", "FINE"],
        cells,
        ["", "Total SOFIPOS", "2000", "1000", "200%", "", ""],
    ]
    result = parse_sofipo_capital(_capital_pdf_7(rows), "ICAP_SOFIPOS_202201.pdf")
    assert [row.status for row in result.rows] == ["verified", "not_verified"]
    assert result.rows[1].reason == reason


def test_company_names_are_compared_without_notes_accents_or_case() -> None:
    assert comparable_company_name("Financiera Planfía 3/") == comparable_company_name(
        "FINANCIERA PLANFIA"
    )
    assert comparable_company_name("Klar") != comparable_company_name("SEFIA")


def test_cli_without_any_source_file_fails_and_keeps_the_previous_output(tmp_path: Path) -> None:
    files = tmp_path / "files"
    files.mkdir()
    output = tmp_path / "out"
    output.mkdir()
    (output / "sofipo_series.csv").write_text("previous", encoding="utf-8")
    result = runner.invoke(
        cli.app,
        ["read-cnbv-sofipo", "--files", str(files), "--output-dir", str(output), "--force"],
    )
    assert result.exit_code == 1
    assert (output / "sofipo_series.csv").read_text(encoding="utf-8") == "previous"


@pytest.mark.parametrize(
    "xml",
    [
        b'<sharedItems><m/><n v="1"/></sharedItems>',
        b'<sharedItems count="3"><n v="1"/></sharedItems>',
    ],
    ids=["item without value", "missing items"],
)
def test_shared_items_that_would_shift_positions_are_rejected(xml: bytes) -> None:
    content = b'<d><cacheField name="cve_concepto">' + xml + b"</cacheField></d>"
    with pytest.raises(SofipoSourceError) as caught:
        _parse_definition_fields(content)
    assert caught.value.code == "table_not_readable"


def test_xml_that_is_not_utf8_is_rejected() -> None:
    reader = _GuardedReader(io.BytesIO("<!DOCTYPE a><a/>".encode("utf-16")), 1000)
    with pytest.raises(SofipoSourceError):
        reader.read()
