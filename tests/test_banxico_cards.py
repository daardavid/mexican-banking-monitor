"""Tests for the offline Banxico credit card comparison PDF reader."""

from __future__ import annotations

import ast
import csv
from dataclasses import replace
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.ingestion.banxico_cards import (
    GROUP_ORDER,
    CardsError,
    CardsFile,
    CardsRow,
    RawCardsDocument,
    RawTableRow,
    build_cards_file,
    extract_cards_pdf,
    validate_cards_folder,
    write_cards_csv,
)

ROOT = Path(__file__).resolve().parents[1]
runner = CliRunner()

TITLES = {
    "classic_up_to_4500": (
        "Comparativo de tarjetas Clásicas y Básicas con límite de crédito "
        "menor o igual a 4,500 pesos. Datos a junio de 2026."
    ),
    "classic_4501_to_8000": (
        "Comparativo de tarjetas Clásicas y Básicas con límite de crédito "
        "mayor a 4,500 pesos y menor o igual a 8,000 pesos. Datos a junio de 2026."
    ),
    "classic_8001_to_15000": (
        "Comparativo de tarjetas Clásicas y Básicas con límite de crédito "
        "mayor a 8,000 pesos y menor o igual a 15,000 pesos. Datos a junio de 2026."
    ),
    "classic_over_15000": (
        "Comparativo de tarjetas Clásicas y Básicas con límite de crédito "
        "de más de 15,000 pesos. Datos a junio de 2026."
    ),
    "gold": "Comparativo de tarjetas Oro. Datos a junio de 2026.",
    "platinum": "Comparativo de tarjetas Platino. Datos a junio de 2026.",
}

FILENAMES = {
    "classic_up_to_4500": "TarjetasClásicas4500.pdf",
    "classic_4501_to_8000": "TarjetasClásicas4501_8000.pdf",
    "classic_8001_to_15000": "TarjetasClásicas8001_15000.pdf",
    "classic_over_15000": "TarjetasClásicas15000.pdf",
    "gold": "TarjetasOro.pdf",
    "platinum": "TarjetasPlatino.pdf",
}


def _row_cells(
    position: int | str,
    name: str = "Card One",
    url: str = "www.example.com/one",
    fee: str = "0",
    cat: str = "30.0",
    page: int = 1,
) -> RawTableRow:
    return RawTableRow(
        page=page,
        cells=(str(position), name, url, fee, cat),
    )


def _default_page_text(rows: list[RawTableRow]) -> str:
    lines = []
    for row in rows:
        cells = [cell for cell in row.cells if cell is not None and cell.strip()]
        if len(cells) == 5:
            lines.append(" ".join(cells))
    return "\n".join([*lines, "Notas relacionadas con la tabla:"])


def _raw(
    rows: list[RawTableRow],
    *,
    group: str = "gold",
    filename: str | None = None,
    title: str | None = None,
    page_texts: tuple[str, ...] | None = None,
) -> RawCardsDocument:
    if page_texts is None:
        page_texts = (
            (title if title is not None else TITLES[group]) + "\n" + _default_page_text(rows),
        )
    return RawCardsDocument(
        filename=filename if filename is not None else FILENAMES[group],
        sha256=sha256(b"fake-pdf").hexdigest(),
        page_texts=page_texts,
        table_rows=tuple(rows),
    )


def _cards_file(
    group: str,
    *,
    month: str = "2026-06-30",
    filename: str | None = None,
) -> CardsFile:
    return CardsFile(
        card_group=group,
        data_month=month,
        filename=filename if filename is not None else FILENAMES[group],
        sha256=sha256(group.encode("utf-8")).hexdigest(),
        rows=(
            CardsRow(
                position=1,
                card_name=f"{group} card",
                information_url="www.example.com/card",
                annual_fee_mxn=Decimal("0"),
                advertised_cat_percent=Decimal("30.0"),
                source_page=1,
            ),
        ),
    )


def _code(callable_: object, *args: object, **kwargs: object) -> str:
    with pytest.raises(CardsError) as error:
        callable_(*args, **kwargs)  # type: ignore[operator]
    return str(error.value.code)


def test_valid_document_builds_rows_and_month_end_date() -> None:
    raw = _raw(
        [_row_cells(1, name="Card One", fee="1,150", cat="30.5")],
        title="Comparativo de tarjetas Oro. Datos a febrero de 2024.",
    )
    cards = build_cards_file(raw)
    assert cards.card_group == "gold"
    assert cards.data_month == "2024-02-29"
    assert cards.filename == "TarjetasOro.pdf"
    assert cards.rows[0].annual_fee_mxn == Decimal("1150")
    assert cards.rows[0].advertised_cat_percent == Decimal("30.5")
    assert cards.rows[0].source_page == 1


def test_title_group_and_filename_accept_accents_and_query_suffix() -> None:
    unaccented = _raw(
        [_row_cells(1)],
        group="classic_up_to_4500",
        filename="TarjetasClasicas4500.pdf?v=1",
    )
    assert build_cards_file(unaccented).card_group == "classic_up_to_4500"
    accented = _raw(
        [_row_cells(1)],
        group="classic_4501_to_8000",
        filename="TarjetasClásicas4501_8000.pdf?download=1",
    )
    assert build_cards_file(accented).card_group == "classic_4501_to_8000"


def test_filename_must_agree_with_title_group() -> None:
    raw = _raw(
        [_row_cells(1)],
        group="platinum",
        filename="TarjetasOro.pdf",
    )
    assert _code(build_cards_file, raw) == "filename_group_mismatch"
    unknown = _raw(
        [_row_cells(1)],
        group="gold",
        filename="other.pdf",
    )
    assert _code(build_cards_file, unknown) == "filename_group_mismatch"


def test_unknown_title_or_group_is_rejected() -> None:
    raw = _raw(
        [_row_cells(1)],
        page_texts=(
            "Comparativo de tarjetas Platino Plus. Datos a junio de 2026.\n"
            "1 Card One www.example.com/one 0 30.0",
        ),
    )
    assert _code(build_cards_file, raw) == "unknown_title_or_group"


def test_missing_data_month_is_rejected() -> None:
    raw = _raw(
        [_row_cells(1)],
        page_texts=("Comparativo de tarjetas Oro.\n1 Card One www.example.com/one 0 30.0",),
    )
    assert _code(build_cards_file, raw) == "data_month_missing"
    bad_month = _raw(
        [_row_cells(1)],
        title="Comparativo de tarjetas Oro. Datos a junioxx de 2026.",
    )
    assert _code(build_cards_file, bad_month) == "data_month_missing"


@pytest.mark.parametrize(
    "cells",
    [
        ("1", "Card One", "www.example.com/one", "0"),
        ("1", "Card One", "www.example.com/one", "0", "30.0", "extra"),
        ("1", "   ", "www.example.com/one", "0", "30.0"),
        ("1", "Card One", "", "0", "30.0"),
        ("1", "Card One", "www.example.com/a b", "0", "30.0"),
        ("1", "Card One", "www.example.com/one", "-1", "30.0"),
        ("1", "Card One", "www.example.com/one", "1,150.50", "30.0"),
        ("1", "Card One", "www.example.com/one", "1,15", "30.0"),
        ("1", "Card One", "www.example.com/one", "0", "0.0"),
        ("1", "Card One", "www.example.com/one", "0", "30"),
        ("1", "Card One", "www.example.com/one", "0", "30.55"),
        ("1", "Card One", "www.example.com/one", "0", "-1.0"),
        ("x", "Card One", "www.example.com/one", "0", "30.0"),
    ],
)
def test_row_must_be_five_valid_cells(cells: tuple[str, ...]) -> None:
    raw = _raw(
        [RawTableRow(page=1, cells=cells)],
        page_texts=("Comparativo de tarjetas Oro. Datos a junio de 2026.",),
    )
    assert _code(build_cards_file, raw) == "row_invalid"


def test_wrapped_cells_join_names_with_space_and_urls_without_space() -> None:
    raw = _raw(
        [
            RawTableRow(
                page=2,
                cells=(
                    "1",
                    "Visa Clásica Garantizada\nInternacional (Bajío)",
                    "www.example.com/Path-\nToCard",
                    "0",
                    None,
                    None,
                    "30.5",
                ),
            )
        ],
        page_texts=(
            "Comparativo de tarjetas Oro. Datos a junio de 2026.\n"
            "1 Visa Clásica Garantizada Internacional (Bajío) "
            "www.example.com/Path-ToCard 0 30.5\n"
            "Notas relacionadas con la tabla:",
        ),
    )
    cards = build_cards_file(raw)
    assert cards.rows[0].card_name == "Visa Clásica Garantizada Internacional (Bajío)"
    assert cards.rows[0].information_url == "www.example.com/Path-ToCard"
    assert cards.rows[0].source_page == 2


def test_positions_must_be_one_to_n_without_gaps() -> None:
    gap = _raw(
        [
            _row_cells(1, name="Card One"),
            _row_cells(3, name="Card Three", cat="31.0"),
        ]
    )
    assert _code(build_cards_file, gap) == "positions_invalid"
    duplicate = _raw(
        [
            _row_cells(1, name="Card One"),
            _row_cells(1, name="Card Two", cat="31.0"),
        ]
    )
    assert _code(build_cards_file, duplicate) == "positions_invalid"
    out_of_order = _raw(
        [
            _row_cells(2, name="Card Two", cat="31.0"),
            _row_cells(1, name="Card One"),
        ]
    )
    assert _code(build_cards_file, out_of_order) == "positions_invalid"


def test_cat_must_be_ascending_and_ties_are_allowed() -> None:
    descending = _raw(
        [
            _row_cells(1, name="Card One", cat="30.0"),
            _row_cells(2, name="Card Two", cat="29.9"),
        ]
    )
    assert _code(build_cards_file, descending) == "cat_not_ascending"
    tie = _raw(
        [
            _row_cells(1, name="Card One", cat="30.0"),
            _row_cells(2, name="Card Two", cat="30.0"),
        ]
    )
    assert len(build_cards_file(tie).rows) == 2


def test_repeated_card_name_is_rejected() -> None:
    raw = _raw(
        [
            _row_cells(1, name="Same Card", cat="30.0"),
            _row_cells(2, name="Same Card", cat="31.0"),
        ]
    )
    assert _code(build_cards_file, raw) == "duplicate_card_name"


def test_text_row_count_must_match_table_rows() -> None:
    raw = _raw(
        [_row_cells(1, name="Card One", cat="30.0")],
        page_texts=(
            "Comparativo de tarjetas Oro. Datos a junio de 2026.\n"
            "1 Card One www.example.com/one 0 30.0\n"
            "2 Card Two www.example.com/two 0 31.0\n"
            "Notas relacionadas con la tabla:",
        ),
    )
    assert _code(build_cards_file, raw) == "text_rows_mismatch"
    stops_at_notes = _raw(
        [_row_cells(1, name="Card One", cat="30.0")],
        page_texts=(
            "Comparativo de tarjetas Oro. Datos a junio de 2026.\n"
            "1 Card One www.example.com/one 0 30.0\n"
            "Notas relacionadas con la tabla:\n"
            "2 Text after notes www.example.com/two 0 31.0",
        ),
    )
    assert len(build_cards_file(stops_at_notes).rows) == 1


def test_text_values_must_equal_the_table() -> None:
    rows = [_row_cells(1, name="Card One", fee="1,696", cat="30.5")]
    for fee in ("169", "2,903"):
        text = f"{TITLES['gold']}\n1 Card One www.example.com/one {fee} 30.5\nNotas relacionadas"
        assert _code(build_cards_file, _raw(rows, page_texts=(text,))) == "text_rows_mismatch"


def test_cut_table_is_rejected() -> None:
    text = f"{TITLES['gold']}\n1 Card One www.example.com/one 0 30.0"
    assert _code(build_cards_file, _raw([_row_cells(1)], page_texts=(text,))) == "table_end_missing"


def test_two_months_or_a_name_in_the_url_cell_are_rejected() -> None:
    title = "Comparativo de tarjetas Oro. Datos a junio de 2026. Datos a mayo de 2026."
    assert _code(build_cards_file, _raw([_row_cells(1)], title=title)) == "data_month_missing"
    swapped = _row_cells(1, name="www.example.com/one", url="Card")
    assert _code(build_cards_file, _raw([swapped])) == "row_invalid"


def test_folder_requires_each_group_once_with_one_month() -> None:
    missing = [_cards_file(group) for group in GROUP_ORDER if group != "platinum"]
    assert _code(validate_cards_folder, missing) == "missing_group"
    repeated = [_cards_file(group) for group in GROUP_ORDER] + [_cards_file("gold")]
    assert _code(validate_cards_folder, repeated) == "repeated_group"
    different_month = [
        _cards_file(group, month="2026-05-31" if group == "gold" else "2026-06-30")
        for group in GROUP_ORDER
    ]
    assert _code(validate_cards_folder, different_month) == "data_month_mismatch"
    ordered = list(reversed([_cards_file(group) for group in GROUP_ORDER]))
    assert [item.card_group for item in validate_cards_folder(ordered)] == list(GROUP_ORDER)


def test_csv_rows_are_ordered_by_group_and_position(tmp_path: Path) -> None:
    first = _cards_file("platinum")
    second = _cards_file("gold")
    second = replace(
        second,
        rows=(
            CardsRow(
                position=1,
                card_name="Card A",
                information_url="www.example.com/a",
                annual_fee_mxn=Decimal("0"),
                advertised_cat_percent=Decimal("30.0"),
                source_page=1,
            ),
            CardsRow(
                position=2,
                card_name="Card B",
                information_url="www.example.com/b",
                annual_fee_mxn=Decimal("1150"),
                advertised_cat_percent=Decimal("31.0"),
                source_page=2,
            ),
        ),
    )
    output = tmp_path / "cards.csv"
    write_cards_csv(output, [first, second])
    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert list(rows[0]) == [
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
    ]
    assert [row["card_group"] for row in rows] == ["gold", "gold", "platinum"]
    assert [row["position"] for row in rows] == ["1", "2", "1"]
    assert rows[1]["annual_fee_mxn"] == "1150"
    assert rows[1]["advertised_cat_percent"] == "31.0"
    assert rows[1]["source_page"] == "2"


def _pdf_escape(raw: str) -> bytes:
    escaped = raw.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    return escaped.encode("cp1252")


def _make_cards_pdf(title: str, rows: list[tuple[str, str, str, str, str]]) -> bytes:
    parts: list[bytes] = [b"BT", b"/F1 8 Tf"]

    def add_text(x: int, top: int, value: str) -> None:
        parts.append(
            b"1 0 0 1 "
            + str(x).encode("ascii")
            + b" "
            + str(792 - top).encode("ascii")
            + b" Tm ("
            + _pdf_escape(value)
            + b") Tj"
        )

    add_text(30, 50, title)
    xs = [30, 80, 240, 450, 510, 580]
    table_top = 100
    row_height = 22
    for index in range(len(rows) + 1):
        y = 792 - (table_top + index * row_height)
        parts.append(f"0.5 w {xs[0]} {y} m {xs[-1]} {y} l S".encode("ascii"))
    for x in xs:
        y1 = 792 - table_top
        y2 = 792 - (table_top + len(rows) * row_height)
        parts.append(f"0.5 w {x} {y1} m {x} {y2} l S".encode("ascii"))
    for row_index, row in enumerate(rows):
        top = table_top + row_index * row_height + 15
        for column_index, value in enumerate(row):
            add_text(xs[column_index] + 4, top, value)
    add_text(30, table_top + len(rows) * row_height + 40, "Notas relacionadas con la tabla:")
    parts.append(b"ET")
    stream = b"\n".join(parts)
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>"
        ),
        b"<< /Length "
        + str(len(stream)).encode("ascii")
        + b" >>\nstream\n"
        + stream
        + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    output = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = [0]
    for index, obj in enumerate(objects, start=1):
        offsets.append(len(output))
        output += f"{index} 0 obj\n".encode("ascii") + obj + b"\nendobj\n"
    xref = len(output)
    output += f"xref\n0 {len(objects) + 1}\n".encode("ascii")
    output += b"0000000000 65535 f \n"
    for offset in offsets[1:]:
        output += f"{offset:010d} 00000 n \n".encode("ascii")
    output += (
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode("ascii")
    return bytes(output)


def _write_cards_folder(
    folder: Path,
    *,
    overrides: dict[str, list[tuple[str, str, str, str, str]]] | None = None,
) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    rows_by_group = {
        group: [
            (
                "1",
                f"{group} Card",
                f"www.example.com/{group}",
                "0",
                "30.0",
            )
        ]
        for group in GROUP_ORDER
    }
    if overrides:
        rows_by_group.update(overrides)
    for group in GROUP_ORDER:
        (folder / FILENAMES[group]).write_bytes(
            _make_cards_pdf(TITLES[group], rows_by_group[group])
        )


def test_cli_writes_csv_and_prints_one_line_per_file(tmp_path: Path) -> None:
    folder = tmp_path / "files"
    _write_cards_folder(folder)
    output = tmp_path / "cards.csv"
    result = runner.invoke(
        cli.app,
        ["read-banxico-cards", "--files", str(folder), "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    with output.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 6
    assert [row["card_group"] for row in rows] == list(GROUP_ORDER)
    assert rows[0]["data_month"] == "2026-06-30"
    assert rows[0]["source_page"] == "1"
    assert len(rows[0]["source_sha256"]) == 64
    for group in GROUP_ORDER:
        assert group in result.output
    assert result.output.count("sha256 ") == 6


def test_cli_error_prints_to_stderr_and_writes_nothing(tmp_path: Path) -> None:
    folder = tmp_path / "files"
    _write_cards_folder(
        folder,
        overrides={
            "gold": [
                (
                    "1",
                    "Bad Card",
                    "www.example.com/bad",
                    "0",
                    "0.0",
                )
            ]
        },
    )
    output = tmp_path / "cards.csv"
    result = runner.invoke(
        cli.app,
        ["read-banxico-cards", "--files", str(folder), "--output", str(output)],
    )
    assert result.exit_code == 1
    assert "row_invalid" in result.output
    assert not output.exists()

    sentinel = tmp_path / "keep.csv"
    sentinel.write_text("keep", encoding="utf-8")
    forced = runner.invoke(
        cli.app,
        [
            "read-banxico-cards",
            "--files",
            str(folder),
            "--output",
            str(sentinel),
            "--force",
        ],
    )
    assert forced.exit_code == 1
    assert sentinel.read_text(encoding="utf-8") == "keep"


def test_extract_cards_pdf_reads_cells_and_page_text() -> None:
    content = _make_cards_pdf(
        TITLES["gold"],
        [("1", "Card One", "www.example.com/one", "1,150", "30.5")],
    )
    raw = extract_cards_pdf(content, "TarjetasOro.pdf")
    assert raw.sha256 == sha256(content).hexdigest()
    assert raw.table_rows[0].cells == (
        "1",
        "Card One",
        "www.example.com/one",
        "1,150",
        "30.5",
    )
    assert "Comparativo de tarjetas Oro" in raw.page_texts[0]
    cards = build_cards_file(raw)
    assert cards.rows[0].annual_fee_mxn == Decimal("1150")


def test_cards_module_uses_no_inexact_binary_numbers() -> None:
    source = (ROOT / "src" / "mx_bank_monitor" / "ingestion" / "banxico_cards.py").read_text(
        encoding="utf-8"
    )
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in {"float", "round"}
        elif isinstance(node, ast.Attribute):
            assert node.attr not in {"__float__", "quantize"}
    assert "float" not in source
    assert "round(" not in source
    assert isinstance(CardsFile, type)
