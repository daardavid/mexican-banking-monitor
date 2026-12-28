"""Tests for the verified CNBV capitalization table reader."""

from __future__ import annotations

import ast
import csv
import io
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
import yaml
from openpyxl.workbook import Workbook
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.cnbv_capital import (
    BANK_INSTITUTION_CODES,
    CapitalRow,
    CapitalTable,
    CapitalTableError,
    isolate_capital_conflicts,
    normalize_bank_name,
    parse_capital_bulletin,
    parse_capital_pdf,
    reconcile_capital,
)
from mx_bank_monitor.persistence.official_indicators import bank_capital_records

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()
PDF_BS = chr(92).encode()
_PERIOD_202401 = "CIFRAS AL 31 DE ENERO DE 2024"


def _pdf_text(raw: str) -> bytes:
    escaped = raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return escaped.encode("cp1252")


def _pdf_bytes(items: list[tuple[int, int, str]]) -> bytes:
    commands: list[bytes] = [b"BT", b"/F1 10 Tf"]
    for x, top, text in items:
        baseline = 792 - top
        commands.append(
            b"1 0 0 1 "
            + str(x).encode()
            + b" "
            + str(baseline).encode()
            + b" Tm ("
            + _pdf_text(text)
            + b") Tj"
        )
    commands.append(b"ET")
    stream = b"\n".join(commands)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        b"<< /Length "
        + str(len(stream)).encode()
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output += f"{index} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(output)
    output += f"xref\n0 {len(objects) + 1}\n".encode()
    output += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        output += f"{offset:010d} 00000 n \n".encode()
    output += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(output)


TOTAL_TEXT = {"CCF": "16.44", "CCB": "18.13", "ICAP": "19.61"}


def _with_total(rows, values):  # type: ignore[no-untyped-def]
    """The readers require the total row, so the tests that do not care about it get one."""
    if not rows or any(str(name).startswith("Total") for name, _, _ in rows):
        return rows
    return [*rows, ("Total Banca Múltiple", values, None)]


def _make_pdf(
    *,
    period_text: str = _PERIOD_202401,
    order: tuple[str, str, str] = ("CCF", "CCB", "ICAP"),
    rows: list[tuple[str, dict[str, str], str | None]] | None = None,
    name_offset: float = -1.5,
    start_top: int = 130,
    total: bool = True,
) -> bytes:
    rows = _with_total(rows, TOTAL_TEXT) if total else rows
    column_x = {"CCF": 220, "CCB": 320, "ICAP": 420}
    labels = {"CCF": "CCF3/", "CCB": "CCB4/", "ICAP": "ICAP"}
    items: list[tuple[int, int, str]] = [(50, 80, period_text)]
    for key in order:
        items.append((column_x[key], 100, labels[key]))
    current_top = start_top
    for name, values, category in rows or []:
        items.append((50, int(current_top + name_offset), name))
        for key in order:
            items.append((column_x[key], current_top, values[key]))
        if category is not None:
            items.append((500, current_top, category))
        current_top += 15
    return _pdf_bytes(items)


def _xlsx_bytes(
    *,
    period_text: str = "Cifras al 31 de enero de 2024 2/",
    order: tuple[str, str, str] = ("CCF", "CCB", "ICAP"),
    rows: list[tuple[str, list[object], object]] | None = None,
    footnote: bool = True,
    total: bool = True,
) -> bytes:
    rows = _with_total(rows, [16.44, 18.13, 19.61]) if total else rows
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Art_121"
    sheet.append([period_text])
    header_labels = {"CCF": "CCF3/\n%", "CCB": "CCB4/\n%", "ICAP": "ICAP\n%"}
    header: list[object] = ["Institución", *(header_labels[key] for key in order), "Categoría 5/"]
    sheet.append(header)
    for name, values, category in rows or []:
        row: list[object] = [name]
        row.extend(values)
        row.append(category)
        sheet.append(row)
    if footnote:
        sheet.append(["1/ Nota"])
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _simple_rows() -> list[tuple[str, dict[str, str], str | None]]:
    return [
        ("BBVA México", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I"),
        ("Total Banca Múltiple", {"CCF": "16.44", "CCB": "18.13", "ICAP": "19.61"}, None),
    ]


def _xlsx_rows() -> list[tuple[str, list[object], object]]:
    return [
        ("BBVA México", [12.153835, 12.3, 12.45], "I"),
        ("Total Banca Múltiple", [16.44, 18.13, 19.61], None),
    ]


def _error_code(func: object, *args: object, **kwargs: object) -> str:
    with pytest.raises(CapitalTableError) as caught:
        assert callable(func)
        func(*args, **kwargs)
    return caught.value.code


def test_bank_names_match_the_reviewed_registry() -> None:
    data = yaml.safe_load((ROOT / "config" / "institutions.yml").read_text(encoding="utf-8"))
    alias_codes: dict[str, str] = {}
    config_codes: set[str] = set()
    for institution in data["institutions"]:
        code = institution["code"]
        config_codes.add(code)
        for alias in institution["aliases"]:
            if alias.get("alias_type") == "source_label":
                alias_codes[alias["value"]] = code
    assert set(BANK_INSTITUTION_CODES.values()) <= config_codes
    for name, code in alias_codes.items():
        if name in BANK_INSTITUTION_CODES:
            assert BANK_INSTITUTION_CODES[name] == code
    assert BANK_INSTITUTION_CODES["Finterra"] == "covalto"
    assert BANK_INSTITUTION_CODES["Banco Covalto (antes:Finterra)"] == "covalto"
    assert BANK_INSTITUTION_CODES["Autofin"] == "kapital"
    assert BANK_INSTITUTION_CODES["Kapital (Antes Autofin)"] == "kapital"
    assert BANK_INSTITUTION_CODES["Forjadores"] == "banfeliz"
    assert BANK_INSTITUTION_CODES["Banfeliz (Antes Forjadores)"] == "banfeliz"
    assert BANK_INSTITUTION_CODES["ABC Capital"] == "uala"
    assert BANK_INSTITUTION_CODES["Banco Ualá"] == "uala"
    assert BANK_INSTITUTION_CODES["Deutsche Bank"] == "citi_mexico"
    assert BANK_INSTITUTION_CODES["CBM Banco"] == "citi_mexico"
    assert BANK_INSTITUTION_CODES["Openbank México"] == "openbank"
    assert BANK_INSTITUTION_CODES["Total Banca Múltiple"] == "banca_multiple_total"


def test_pdf_reads_column_order_from_header_both_ways() -> None:
    first = parse_capital_pdf(
        _make_pdf(
            order=("CCF", "CCB", "ICAP"),
            rows=[
                ("BBVA México", {"CCF": "10.01", "CCB": "11.02", "ICAP": "12.03"}, "I")
            ],
        ),
        "ICAP_BM_202401.pdf",
    )
    second = parse_capital_pdf(
        _make_pdf(
            order=("ICAP", "CCB", "CCF"),
            rows=[
                ("BBVA México", {"CCF": "20.01", "CCB": "21.02", "ICAP": "22.03"}, "II")
            ],
        ),
        "ICAP_BM_202401.pdf",
    )
    row = first.rows[0]
    assert (row.ccf, row.ccb, row.icap) == (
        Decimal("10.01"),
        Decimal("11.02"),
        Decimal("12.03"),
    )
    row2 = second.rows[0]
    assert (row2.ccf, row2.ccb, row2.icap) == (
        Decimal("20.01"),
        Decimal("21.02"),
        Decimal("22.03"),
    )
    assert row2.category == "II"
    assert first.kind == "pdf"
    assert first.sha256 == sha256(
        _make_pdf(
            order=("CCF", "CCB", "ICAP"),
            rows=[
                ("BBVA México", {"CCF": "10.01", "CCB": "11.02", "ICAP": "12.03"}, "I")
            ],
        )
    ).hexdigest()


def test_bulletin_reads_column_order_from_header_both_ways() -> None:
    content = _xlsx_bytes(
        order=("ICAP", "CCB", "CCF"),
        rows=[
            ("BBVA México", [22.03, 21.02, 20.01], "I"),
            ("Total Banca Múltiple", [22.03, 21.02, 20.01], None),
        ],
    )
    table = parse_capital_bulletin(content, "BE_BM_202402.xlsx")
    assert table.period == "202401"
    row = table.rows[0]
    assert (row.ccf, row.ccb, row.icap) == (
        Decimal("20.01"),
        Decimal("21.02"),
        Decimal("22.03"),
    )
    assert row.locator == "Art_121!row 3"
    assert table.kind == "bulletin"
    assert table.sha256 == sha256(content).hexdigest()


def test_pdf_name_above_numbers_and_footnote_names() -> None:
    table = parse_capital_pdf(
        _make_pdf(
            rows=[
                ("CIBanco6/", {"CCF": "10.00", "CCB": "11.00", "ICAP": "12.00"}, "I"),
                ("Bankaool 6/", {"CCF": "10.00", "CCB": "11.00", "ICAP": "12.00"}, None),
                ("Openbank México*", {"CCF": "10.00", "CCB": "11.00", "ICAP": "12.00"}, "I"),
            ]
        ),
        "ICAP_BM_202401.pdf",
    )
    assert [row.source_label for row in table.rows] == [
        "CIBanco",
        "Bankaool",
        "Openbank México",
        "Total Banca Múltiple",
    ]
    assert [row.institution_code for row in table.rows] == ["cibanco", "bankaool", "openbank", None]
    assert table.rows[0].locator.startswith("page 1, line ")
    assert normalize_bank_name("Bankaool 6/") == "Bankaool"


def test_pdf_without_a_readable_table_is_table_not_readable() -> None:
    content = _pdf_bytes(
        [
            (50, 80, "CIFRAS AL 31 DE ENERO DE 2025 1/"),
        ]
    )
    assert _error_code(parse_capital_pdf, content, "ICAP_BM_202501.pdf") == "table_not_readable"


def test_pdf_header_not_recognized_with_partial_header() -> None:
    content = _pdf_bytes(
        [
            (50, 80, _PERIOD_202401),
            (220, 100, "CCF3/"),
            (320, 100, "CCB4/"),
            (50, 130, "BBVA México"),
            (220, 130, "12.15"),
            (320, 130, "12.30"),
            (420, 130, "12.45"),
        ]
    )
    assert _error_code(parse_capital_pdf, content, "ICAP_BM_202401.pdf") == "header_not_recognized"


def test_period_mismatch_and_month_text_variants() -> None:
    wrong_pdf = _make_pdf(
        period_text="CIFRAS AL 31 DE ENERO DE 2024",
        rows=[("BBVA México", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I")],
    )
    assert _error_code(parse_capital_pdf, wrong_pdf, "ICAP_BM_202402.pdf") == "period_mismatch"
    bad_month_xlsx = _xlsx_bytes(
        period_text="Cifras al 31 de mesmalo de 2024",
        rows=[("BBVA México", [12.15, 12.3, 12.45], "I")],
    )
    assert (
        _error_code(parse_capital_bulletin, bad_month_xlsx, "BE_BM_202402.xlsx")
        == "period_mismatch"
    )
    without_second_de = _make_pdf(
        period_text="CIFRAS AL 28 DE FEBRERO 2024",
        rows=[("BBVA México", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I")],
    )
    table = parse_capital_pdf(without_second_de, "ICAP_BM_202402.pdf")
    assert table.period == "202402"
    bulletin = parse_capital_bulletin(
        _xlsx_bytes(rows=[("BBVA México", [12.15, 12.3, 12.45], "I")]),
        "BE_BM_202402.xlsx",
    )
    assert bulletin.period == "202401"


def test_unknown_and_duplicate_bank_errors() -> None:
    unknown_pdf = _make_pdf(
        rows=[("Banco Inexistente", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I")]
    )
    assert _error_code(parse_capital_pdf, unknown_pdf, "ICAP_BM_202401.pdf") == "unknown_bank"
    unknown_xlsx = _xlsx_bytes(rows=[("Banco Inexistente", [12.15, 12.3, 12.45], "I")])
    assert (
        _error_code(parse_capital_bulletin, unknown_xlsx, "BE_BM_202402.xlsx") == "unknown_bank"
    )
    duplicate_pdf = _make_pdf(
        rows=[
            ("Banco Covalto", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I"),
            ("Finterra", {"CCF": "12.16", "CCB": "12.31", "ICAP": "12.46"}, "I"),
        ]
    )
    assert _error_code(parse_capital_pdf, duplicate_pdf, "ICAP_BM_202401.pdf") == "duplicate_bank"


def test_order_violated_requires_ccf_le_ccb_le_icap() -> None:
    pdf = _make_pdf(
        rows=[("BBVA México", {"CCF": "15.00", "CCB": "14.99", "ICAP": "16.00"}, "I")]
    )
    assert _error_code(parse_capital_pdf, pdf, "ICAP_BM_202401.pdf") == "order_violated"
    xlsx = _xlsx_bytes(rows=[("BBVA México", [15.0, 14.99, 16.0], "I")])
    assert _error_code(parse_capital_bulletin, xlsx, "BE_BM_202402.xlsx") == "order_violated"


def test_number_line_without_name_is_row_not_recognized() -> None:
    content = _pdf_bytes(
        [
            (50, 80, _PERIOD_202401),
            (220, 100, "CCF3/"),
            (320, 100, "CCB4/"),
            (420, 100, "ICAP"),
            (220, 130, "12.15"),
            (320, 130, "12.30"),
            (420, 130, "12.45"),
        ]
    )
    assert (
        _error_code(parse_capital_pdf, content, "ICAP_BM_202401.pdf") == "row_not_recognized"
    )
    xlsx = _xlsx_bytes(rows=[("", [12.15, 12.3, 12.45], "I")])
    assert (
        _error_code(parse_capital_bulletin, xlsx, "BE_BM_202402.xlsx") == "row_not_recognized"
    )


def test_empty_table_reports_empty() -> None:
    pdf = _make_pdf(rows=[])
    assert _error_code(parse_capital_pdf, pdf, "ICAP_BM_202401.pdf") == "empty"
    xlsx = _xlsx_bytes(rows=[])
    assert _error_code(parse_capital_bulletin, xlsx, "BE_BM_202402.xlsx") == "empty"


def test_comma_thousands_and_three_digit_percentages() -> None:
    pdf = _make_pdf(
        rows=[
            ("Banco S3", {"CCF": "1,234.56", "CCB": "1,300.00", "ICAP": "1,456.78"}, "I")
        ]
    )
    row = parse_capital_pdf(pdf, "ICAP_BM_202401.pdf").rows[0]
    assert (row.ccf, row.ccb, row.icap) == (
        Decimal("1234.56"),
        Decimal("1300.00"),
        Decimal("1456.78"),
    )
    xlsx = _xlsx_bytes(rows=[("Banco S3", [999.99, 1234.56, 1500.25], "I")])
    row2 = parse_capital_bulletin(xlsx, "BE_BM_202402.xlsx").rows[0]
    assert (row2.ccf, row2.ccb, row2.icap) == (
        Decimal("999.99"),
        Decimal("1234.56"),
        Decimal("1500.25"),
    )


def test_reconcile_equal_uses_bulletin_values_and_keeps_provenance() -> None:
    pdf_bytes = _make_pdf(rows=_simple_rows())
    xlsx_bytes = _xlsx_bytes(rows=_xlsx_rows())
    pdf = parse_capital_pdf(pdf_bytes, "ICAP_BM_202401.pdf")
    bulletin = parse_capital_bulletin(xlsx_bytes, "BE_BM_202402.xlsx")
    month = reconcile_capital([pdf, bulletin])[0]
    assert month.status == "verified_two_files"
    assert month.files == ("BE_BM_202402.xlsx", "ICAP_BM_202401.pdf")
    first = month.rows[0]
    assert first.ccf == Decimal("12.153835")
    assert first.ccb == Decimal("12.3")
    assert first.icap == Decimal("12.45")
    assert first.locator == "Art_121!row 3"
    assert first.sha256 == sha256(xlsx_bytes).hexdigest()
    assert first.files == ("BE_BM_202402.xlsx", "ICAP_BM_202401.pdf")
    assert first.sha256s == (
        sha256(xlsx_bytes).hexdigest(),
        sha256(pdf_bytes).hexdigest(),
    )
    assert first.locators[0].startswith("Art_121!row ")
    assert first.locators[1].startswith("page 1, line ")
    total = month.rows[1]
    assert total.source_label == "Total Banca Múltiple"
    assert total.institution_code is None
    assert total.bank_code == "banca_multiple_total"


def test_reconcile_tolerance_boundary_and_one_cent_conflict() -> None:
    pdf = parse_capital_pdf(
        _make_pdf(rows=[("BBVA México", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I")]),
        "ICAP_BM_202401.pdf",
    )
    at_boundary = parse_capital_bulletin(
        _xlsx_bytes(rows=[("BBVA México", [12.155, 12.3, 12.45], "I")]),
        "BE_BM_202402.xlsx",
    )
    assert reconcile_capital([pdf, at_boundary])[0].status == "verified_two_files"
    one_cent = parse_capital_bulletin(
        _xlsx_bytes(rows=[("BBVA México", [12.16, 12.3, 12.45], "I")]),
        "BE_BM_202402.xlsx",
    )
    conflict = reconcile_capital([pdf, one_cent])[0]
    assert conflict.status == "conflict"
    assert conflict.rows == ()
    assert any("CCF" in item for item in conflict.differences)


def test_reconcile_different_bank_sets_conflict() -> None:
    pdf = parse_capital_pdf(
        _make_pdf(
            rows=[
                ("BBVA México", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I"),
                ("Banorte", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I"),
            ]
        ),
        "ICAP_BM_202401.pdf",
    )
    bulletin = parse_capital_bulletin(
        _xlsx_bytes(
            rows=[
                ("BBVA México", [12.15, 12.3, 12.45], "I"),
                ("Banregio", [12.15, 12.3, 12.45], "I"),
            ]
        ),
        "BE_BM_202402.xlsx",
    )
    month = reconcile_capital([pdf, bulletin])[0]
    assert month.status == "conflict"
    assert month.rows == ()
    assert any("missing bank banorte" in item for item in month.differences)
    assert any("extra bank banregio" in item for item in month.differences)


def test_single_file_months_and_two_bulletins() -> None:
    pdf_bytes = _make_pdf(rows=_simple_rows())
    xlsx_bytes = _xlsx_bytes(rows=_xlsx_rows())
    pdf = parse_capital_pdf(pdf_bytes, "ICAP_BM_202401.pdf")
    only_pdf = reconcile_capital([pdf])[0]
    assert only_pdf.status == "single_file"
    assert only_pdf.files == ("ICAP_BM_202401.pdf",)
    assert only_pdf.rows[0].locator.startswith("page 1, line ")
    only_bulletin = reconcile_capital(
        [parse_capital_bulletin(xlsx_bytes, "BE_BM_202402.xlsx")]
    )[0]
    assert only_bulletin.status == "single_file"
    assert only_bulletin.files == ("BE_BM_202402.xlsx",)
    assert only_bulletin.rows[0].ccf == Decimal("12.153835")
    bulletin_two = parse_capital_bulletin(xlsx_bytes, "BE_BM_202401.xlsx")
    first_bulletin = parse_capital_bulletin(xlsx_bytes, "BE_BM_202402.xlsx")
    month = reconcile_capital([pdf, first_bulletin, bulletin_two])[0]
    assert month.status == "verified_two_files"
    assert month.rows[0].files == (
        "BE_BM_202401.xlsx",
        "BE_BM_202402.xlsx",
        "ICAP_BM_202401.pdf",
    )
    bad_two = parse_capital_bulletin(
        _xlsx_bytes(rows=[("BBVA México", [12.16, 12.3, 12.45], "I")]),
        "BE_BM_202401.xlsx",
    )
    conflict = reconcile_capital([pdf, first_bulletin, bad_two])[0]
    assert conflict.status == "conflict"


def test_cli_writes_csv_and_handles_warnings_conflicts_and_force(tmp_path: Path) -> None:
    folder = tmp_path / "files"
    folder.mkdir()
    (folder / "ICAP_BM_202401.pdf").write_bytes(_make_pdf(rows=_simple_rows()))
    (folder / "BE_BM_202402.xlsx").write_bytes(_xlsx_bytes(rows=_xlsx_rows()))
    (folder / "ICAP_BM_202402.pdf").write_bytes(
        _make_pdf(
            period_text="CIFRAS AL 29 DE FEBRERO DE 2024",
            rows=[("Bansí", {"CCF": "10.00", "CCB": "11.00", "ICAP": "12.00"}, "I")],
        )
    )
    (folder / "ICAP_BM_202501.pdf").write_bytes(
        _pdf_bytes([(50, 80, "CIFRAS AL 31 DE ENERO DE 2025 1/")])
    )
    output = tmp_path / "capital.csv"
    result = runner.invoke(
        cli.app,
        ["read-cnbv-capital", "--files", str(folder), "--output", str(output)],
    )
    assert result.exit_code == 0
    assert "period 202401 verified_two_files banks=2" in result.output
    assert "period 202402 single_file banks=2" in result.output
    assert "ICAP_BM_202501.pdf" in result.output
    assert "table_not_readable" in result.output
    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert list(rows[0]) == [
        "period",
        "institution_code",
        "bank_label",
        "ccf",
        "ccb",
        "icap",
        "category",
        "status",
        "files",
        "sha256",
        "locators",
    ]
    assert len(rows) == 4
    assert rows[0]["period"] == "202401"
    assert rows[0]["institution_code"] == "bbva_mexico"
    assert rows[0]["bank_label"] == "BBVA México"
    assert rows[0]["ccf"] == "12.153835"
    assert rows[0]["status"] == "verified_two_files"
    assert rows[0]["files"] == "BE_BM_202402.xlsx;ICAP_BM_202401.pdf"
    assert rows[1]["institution_code"] == "banca_multiple_total"
    assert rows[2]["period"] == "202402"
    assert rows[2]["bank_label"] == "Bansí"
    assert rows[2]["status"] == "single_file"

    conflict_folder = tmp_path / "conflict"
    conflict_folder.mkdir()
    (conflict_folder / "ICAP_BM_202401.pdf").write_bytes(_make_pdf(rows=_simple_rows()))
    (conflict_folder / "BE_BM_202402.xlsx").write_bytes(_xlsx_bytes(rows=_xlsx_rows()))
    (conflict_folder / "ICAP_BM_202403.pdf").write_bytes(
        _make_pdf(
            period_text="CIFRAS AL 31 DE MARZO DE 2024",
            rows=[("BBVA México", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I")],
        )
    )
    (conflict_folder / "BE_BM_202404.xlsx").write_bytes(
        _xlsx_bytes(
            period_text="Cifras al 31 de marzo de 2024 2/",
            rows=[("BBVA México", [12.16, 12.3, 12.45], "I")],
        )
    )
    conflict_output = tmp_path / "conflict.csv"
    conflict_result = runner.invoke(
        cli.app,
        ["read-cnbv-capital", "--files", str(conflict_folder), "--output", str(conflict_output)],
    )
    assert conflict_result.exit_code == 1
    assert "conflict" in conflict_result.output
    with conflict_output.open(encoding="utf-8", newline="") as handle:
        conflict_rows = list(csv.DictReader(handle))
    assert {row["period"] for row in conflict_rows} == {"202401"}

    sentinel = tmp_path / "keep.csv"
    sentinel.write_text("keep", encoding="utf-8")
    refused = runner.invoke(
        cli.app,
        ["read-cnbv-capital", "--files", str(folder), "--output", str(sentinel)],
    )
    assert refused.exit_code == 1
    assert sentinel.read_text(encoding="utf-8") == "keep"
    forced = runner.invoke(
        cli.app,
        [
            "read-cnbv-capital",
            "--files",
            str(folder),
            "--output",
            str(sentinel),
            "--force",
        ],
    )
    assert forced.exit_code == 0
    assert sentinel.read_text(encoding="utf-8").startswith("period,")


def test_cli_unknown_bank_exits_one(tmp_path: Path) -> None:
    folder = tmp_path / "unknown"
    folder.mkdir()
    (folder / "ICAP_BM_202401.pdf").write_bytes(
        _make_pdf(
            rows=[("Banco Inexistente", {"CCF": "12.15", "CCB": "12.30", "ICAP": "12.45"}, "I")]
        )
    )
    output = tmp_path / "out.csv"
    result = runner.invoke(
        cli.app,
        ["read-cnbv-capital", "--files", str(folder), "--output", str(output)],
    )
    assert result.exit_code == 1
    assert "unknown_bank" in result.output


def test_capital_module_uses_no_inexact_binary_numbers() -> None:
    source = (
        ROOT / "src" / "mx_bank_monitor" / "ingestion" / "cnbv_capital.py"
    ).read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in {"float", "round"}
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"__float__", "quantize"}
    assert "float" not in source
    assert "round(" not in source
    assert isinstance(CapitalRow, type)


def _letter_spaced(items: list[tuple[int, int, str]]) -> bytes:
    """Place each letter on its own, as some official files do."""
    placed: list[tuple[int, int, str]] = []
    for left, top, text in items:
        for character in text.replace(" ", ""):
            placed.append((left, top, character))
            left += 6 if character in "Il/.i" else 9
    return _pdf_bytes(placed)


def test_pdf_with_separated_letters_is_read_by_cell() -> None:
    content = _letter_spaced(
        [
            (20, 80, "CIFRAS AL 31 DE ENERO DE 2025"),
            (240, 100, "CCB2/"),
            (340, 100, "CCF3/"),
            (440, 100, "ICAP4/"),
            (20, 130, "Banco Azteca"),
            (240, 130, "13.89"),
            (340, 130, "12.89"),
            (440, 130, "14.43"),
            (540, 130, "I"),
            (100, 143, "6/"),
            (20, 146, "Bankaool"),
            (240, 145, "8.79"),
            (340, 145, "8.79"),
            (440, 145, "8.79"),
            (540, 145, "II"),
            (20, 160, "Total Banca Múltiple"),
            (240, 160, "17.61"),
            (340, 160, "16.16"),
            (440, 160, "19.46"),
            (20, 175, "1/Proporcionada"),
        ]
    )
    table = parse_capital_pdf(content, "ICAP_BM_202501.pdf")
    assert [
        (r.source_label, str(r.ccf), str(r.ccb), str(r.icap), r.category) for r in table.rows
    ] == [
        ("Banco Azteca", "12.89", "13.89", "14.43", "I"),
        ("Bankaool", "8.79", "8.79", "8.79", "II"),
        ("Total Banca Múltiple", "16.16", "17.61", "19.46", None),
    ]


def test_a_table_cut_before_its_total_is_rejected() -> None:
    values = {"CCF": "10.00", "CCB": "11.00", "ICAP": "12.00"}
    pdf = _make_pdf(rows=[("Banorte", values, "I")], total=False)
    assert _error_code(parse_capital_pdf, pdf, "ICAP_BM_202401.pdf") == "table_incomplete"
    bulletin = _xlsx_bytes(rows=[("Banorte", [10.0, 11.0, 12.0], "I")], total=False)
    assert _error_code(parse_capital_bulletin, bulletin, "BE_BM_202402.xlsx") == "table_incomplete"


def _table_with(extra: list[tuple[int, int, str]]) -> bytes:
    return _pdf_bytes(
        [
            (50, 80, _PERIOD_202401),
            (220, 100, "CCF3/"),
            (320, 100, "CCB4/"),
            (420, 100, "ICAP"),
            *extra,
            (50, 160, "Total Banca Múltiple"),
            (220, 160, "16.44"),
            (320, 160, "18.13"),
            (420, 160, "19.61"),
        ]
    )


@pytest.mark.parametrize(
    "extra",
    [
        [(50, 130, "HSBC")],
        [(50, 130, "HSBC"), (320, 130, "12.15"), (420, 130, "12.30"), (520, 130, "12.45")],
        [
            (50, 130, "HSBC"),
            (220, 130, "12.15"),
            (320, 130, "12.30"),
            (420, 130, "12.45"),
            (500, 130, "N.A. x"),
        ],
        [
            (50, 175, "HSBC"),
            (220, 175, "12.15"),
            (320, 175, "12.30"),
            (420, 175, "12.45"),
        ],
    ],
    ids=["no numbers", "shifted columns", "unknown category", "after the total"],
)
def test_a_bank_line_is_never_skipped_or_shifted(extra: list[tuple[int, int, str]]) -> None:
    content = _table_with(extra)
    assert _error_code(parse_capital_pdf, content, "ICAP_BM_202401.pdf") == "row_not_recognized"


def test_corrupt_files_and_wrong_bulletin_months_have_their_own_code() -> None:
    assert _error_code(parse_capital_pdf, b"x", "ICAP_BM_202401.pdf") == "file_corrupt"
    assert _error_code(parse_capital_bulletin, b"x", "BE_BM_202401.xlsx") == "file_corrupt"
    late = _xlsx_bytes(rows=_xlsx_rows())
    assert _error_code(parse_capital_bulletin, late, "BE_BM_202404.xlsx") == "period_mismatch"


def _conflict_table(kind: str, values: dict[str, str]) -> CapitalTable:
    return CapitalTable(
        period="202501",
        kind="pdf" if kind == "pdf" else "bulletin",
        filename="ICAP_BM_202501.pdf" if kind == "pdf" else "BE_BM_202502.xlsx",
        sha256=("a" if kind == "pdf" else "b") * 64,
        rows=tuple(
            CapitalRow(code, code, Decimal(value), Decimal(value), Decimal(value), "I", code)
            for code, value in values.items()
        ),
    )


def test_isolate_capital_conflicts_leaves_only_the_disputed_bank_without_a_value() -> None:
    pdf = _conflict_table("pdf", {"hsbc": "15.00", "bankaool": "8.79", "banorte": "20.00"})
    bulletin = _conflict_table("xlsx", {"hsbc": "15.00", "bankaool": "14.05", "banorte": "20.00"})
    months = reconcile_capital([pdf, bulletin])
    assert months[0].status == "conflict"
    (month,) = isolate_capital_conflicts([pdf, bulletin], months)
    assert month.status == "verified_two_files"
    assert [row.institution_code for row in month.rows] == ["hsbc", "banorte"]
    assert [row.institution_code for row in month.disputed] == ["bankaool"]
    records = {
        (item.subject_code, item.indicator_code): item for item in bank_capital_records([month])
    }
    disputed = records[("bankaool", "bank_icap")]
    assert disputed.indicator_value is None
    assert disputed.verification_status == "not_verified"
    assert disputed.category is None
    assert records[("hsbc", "bank_icap")].indicator_value == Decimal("15.00")


def test_isolate_capital_conflicts_disputes_a_bank_present_in_one_file_only() -> None:
    pdf = _conflict_table("pdf", {"hsbc": "15.00", "bankaool": "8.79"})
    bulletin = _conflict_table("xlsx", {"hsbc": "15.00", "banorte": "20.00"})
    months = reconcile_capital([pdf, bulletin])
    (month,) = isolate_capital_conflicts([pdf, bulletin], months)
    assert [row.institution_code for row in month.rows] == ["hsbc"]
    assert [row.institution_code for row in month.disputed] == ["bankaool", "banorte"]


def test_isolate_capital_conflicts_without_a_pdf_disputes_every_bank() -> None:
    first = _conflict_table("xlsx", {"hsbc": "15.00"})
    second = replace(first, filename="BE_BM_202503.xlsx")
    months = reconcile_capital([first, second])
    (month,) = isolate_capital_conflicts([first, second], months)
    assert month.rows == ()
    assert [row.institution_code for row in month.disputed] == ["hsbc"]
    assert all(item.indicator_value is None for item in bank_capital_records([month]))
