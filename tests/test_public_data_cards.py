from __future__ import annotations

import copy
import csv
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import quote

import pytest
import yaml
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.domain.savings_rates import mexico_city_date
from mx_bank_monitor.ingestion import banxico_cards_download as cards_download
from mx_bank_monitor.ingestion.banxico_cards import CARD_PDF_FILENAMES
from mx_bank_monitor.ingestion.http import DownloadedArtifact
from mx_bank_monitor.ingestion.public_data import (
    CARD_GROUP_IDS,
    CARDS_GROUPS,
    CARDS_SOURCE,
    CARDS_SOURCE_URL,
    MAX_CARD_CHANGES,
    PublicDataError,
    apply_public_cards_update,
    cards_equal_ignoring_generado,
    check_cards_file,
    validate_cards_history,
    validate_cards_payload,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
runner = CliRunner()


def _today() -> date:
    return mexico_city_date(datetime.now(UTC))


def _month(day: date, months_back: int = 0) -> date:
    total = day.year * 12 + day.month - 1 - months_back
    year, month_index = divmod(total, 12)
    return date(year, month_index + 1, 1)


def _cat(base: int) -> str:
    return str(Decimal(base).quantize(Decimal("0.1")))


def _cards_payload(
    *,
    month: date,
    generado: date | None = None,
    per_group: int = 2,
) -> dict[str, Any]:
    cards: list[dict[str, str]] = []
    for group in CARD_GROUP_IDS:
        for index in range(1, per_group + 1):
            cards.append(
                {
                    "group": group,
                    "name": f"{group} card {index}",
                    "fee": str(index * 100),
                    "cat": _cat(30 + index),
                    "url": f"https://example.test/{group}/{index}",
                }
            )
    return {
        "source": CARDS_SOURCE,
        "url": CARDS_SOURCE_URL,
        "data_month": month.isoformat(),
        "generado": (generado or _today()).isoformat(),
        "groups": [{"id": group_id, "label": label} for group_id, label in CARDS_GROUPS],
        "cards": cards,
    }


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return path


def _invoke_check(
    tmp_path: Path,
    new_payload: object,
    current_payload: object | None = None,
) -> Any:
    new_path = _write_json(tmp_path / "new.json", new_payload)
    args = ["check-public-data", "--kind", "tarjetas", "--new", str(new_path)]
    if current_payload is not None:
        current_path = _write_json(tmp_path / "current.json", current_payload)
        args += ["--current", str(current_path)]
    return runner.invoke(cli.app, args)


def _csv_rows(month: date) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for group in CARD_GROUP_IDS:
        rows.append(
            {
                "data_month": month.isoformat(),
                "card_group": group,
                "position": "1",
                "card_name": f"{group} card / one",
                "information_url": f"www.example.test/{group}",
                "annual_fee_mxn": "1150",
                "advertised_cat_percent": "30.0",
                "source_file": "source.pdf",
                "source_sha256": "a" * 64,
                "source_page": "1",
            }
        )
    return rows


def _write_cards_csv(path: Path, rows: list[dict[str, str]]) -> Path:
    if not rows:
        path.write_text("", encoding="utf-8")
        return path
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return path


def test_export_public_cards_happy_path_matches_site_contract(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    cards = _write_cards_csv(tmp_path / "cards.csv", _csv_rows(month))
    output = tmp_path / "tarjetas.json"
    result = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(cards), "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert list(payload) == ["source", "url", "data_month", "generado", "groups", "cards"]
    assert payload["source"] == CARDS_SOURCE
    assert payload["url"] == CARDS_SOURCE_URL
    assert payload["data_month"] == month.isoformat()
    assert payload["generado"] == _today().isoformat()
    assert "guardado_en_monitor" not in payload
    assert payload["groups"] == [
        {"id": group_id, "label": label} for group_id, label in CARDS_GROUPS
    ]
    assert [card["group"] for card in payload["cards"]] == list(CARD_GROUP_IDS)
    first = payload["cards"][0]
    assert list(first) == ["group", "name", "fee", "cat", "url"]
    assert first["name"] == "classic_up_to_4500 card / one"
    assert first["fee"] == "1150"
    assert first["cat"] == "30"
    assert first["url"] == "https://www.example.test/classic_up_to_4500"
    validated = validate_cards_payload(payload, label="exported")
    assert len(validated.cards) == 6


def test_export_public_cards_requires_force_and_writes_nothing_on_error(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    cards = _write_cards_csv(tmp_path / "cards.csv", _csv_rows(month))
    output = tmp_path / "tarjetas.json"
    output.write_text("keep me\n", encoding="utf-8")
    refused = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(cards), "--output", str(output)],
    )
    assert refused.exit_code == 1
    assert "use --force" in refused.output
    assert output.read_text(encoding="utf-8") == "keep me\n"

    bad_rows = _csv_rows(month)
    bad_rows[0]["advertised_cat_percent"] = "0.0"
    bad = _write_cards_csv(tmp_path / "bad.csv", bad_rows)
    failed = runner.invoke(
        cli.app,
        [
            "export-public-cards",
            "--cards",
            str(bad),
            "--output",
            str(output),
            "--force",
        ],
    )
    assert failed.exit_code == 1
    assert output.read_text(encoding="utf-8") == "keep me\n"

    good = runner.invoke(
        cli.app,
        [
            "export-public-cards",
            "--cards",
            str(cards),
            "--output",
            str(output),
            "--force",
        ],
    )
    assert good.exit_code == 0, good.output
    assert json.loads(output.read_text(encoding="utf-8"))["data_month"] == month.isoformat()


@pytest.mark.parametrize(
    ("mutation", "fragment"),
    [
        (
            lambda rows, m: [row.pop("card_name", None) for row in rows],
            "faltan columnas",
        ),
        (lambda rows, m: rows[0].__setitem__("card_group", "other"), "grupo desconocido"),
        (lambda rows, m: rows[0].__setitem__("position", "0"), "posición inválida"),
        (lambda rows, m: rows[0].__setitem__("annual_fee_mxn", "-1"), "negativa"),
        (lambda rows, m: rows[0].__setitem__("annual_fee_mxn", "1.5"), "peso entero"),
        (lambda rows, m: rows[0].__setitem__("annual_fee_mxn", "NaN"), "anualidad inválida"),
        (lambda rows, m: rows[0].__setitem__("advertised_cat_percent", "0.0"), "CAT"),
        (lambda rows, m: rows[0].__setitem__("advertised_cat_percent", "NaN"), "CAT"),
        (lambda rows, m: rows[0].__setitem__("information_url", "ftp://x"), "URL inválida"),
        (
            lambda rows, m: rows[1].__setitem__("data_month", "2020-01-31"),
            "mismo en todas",
        ),
    ],
)
def test_export_public_cards_rejects_invalid_csv_rows(
    tmp_path: Path,
    mutation: Any,
    fragment: str,
) -> None:
    rows = _csv_rows(_month(_today(), 1))
    mutation(rows, _month(_today(), 1))
    cards = _write_cards_csv(tmp_path / "cards.csv", rows)
    output = tmp_path / "tarjetas.json"
    result = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(cards), "--output", str(output)],
    )
    assert result.exit_code == 1
    assert fragment in result.output
    assert not output.exists()


def test_export_public_cards_rejects_position_gap_and_extra_columns(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    rows = _csv_rows(month)
    rows[1]["position"] = "3"
    gap = _write_cards_csv(tmp_path / "gap.csv", rows)
    output = tmp_path / "out.json"
    failed = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(gap), "--output", str(output)],
    )
    assert failed.exit_code == 1
    assert "posiciones" in failed.output
    assert not output.exists()

    extra = tmp_path / "extra.csv"
    base = _write_cards_csv(tmp_path / "base.csv", _csv_rows(month))
    lines = base.read_text(encoding="utf-8").splitlines()
    extra.write_text(
        "\n".join([lines[0], *[line + ",x" for line in lines[1:]]]) + "\n",
        encoding="utf-8",
    )
    failed_extra = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(extra), "--output", str(output)],
    )
    assert failed_extra.exit_code == 1
    assert "sobran columnas" in failed_extra.output


def test_export_public_cards_rejects_damaged_or_overlong_csv(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    cards = _write_cards_csv(tmp_path / "cards.csv", _csv_rows(month))
    binary = tmp_path / "binary.csv"
    binary.write_bytes(b"\xff\xfe\x00")
    output = tmp_path / "out.json"
    bad_utf8 = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(binary), "--output", str(output)],
    )
    assert bad_utf8.exit_code == 1
    assert "UTF-8" in bad_utf8.output
    assert not output.exists()

    huge_rows = _csv_rows(month)
    huge_rows[0]["card_name"] = "x" * 1_000_000
    huge = _write_cards_csv(tmp_path / "huge.csv", huge_rows)
    too_big = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(huge), "--output", str(output)],
    )
    assert too_big.exit_code == 1
    assert "1 MB" in too_big.output
    assert not output.exists()

    link = tmp_path / "link.csv"
    try:
        link.symlink_to(cards)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    symlinked = runner.invoke(
        cli.app,
        ["export-public-cards", "--cards", str(link), "--output", str(output)],
    )
    assert symlinked.exit_code == 1
    assert "symlink" in symlinked.output
    assert not output.exists()


def test_check_public_cards_accepts_valid_new_and_equal_except_generado(
    tmp_path: Path,
) -> None:
    month = _month(_today(), 1)
    current = _cards_payload(month=month, generado=_today() - timedelta(days=1))
    new = copy.deepcopy(current)
    new["generado"] = _today().isoformat()
    assert cards_equal_ignoring_generado(new, current)
    result = _invoke_check(tmp_path, new, current)
    assert result.exit_code == 0, result.output
    only_new = _invoke_check(tmp_path, new)
    assert only_new.exit_code == 0, only_new.output


@pytest.mark.parametrize(
    ("mutation", "fragment"),
    [
        (lambda p: p.pop("generado"), "missing generado"),
        (lambda p: p.__setitem__("extra", 1), "unexpected extra"),
        (lambda p: p.__setitem__("source", "Otro"), "source"),
        (lambda p: p.__setitem__("url", "https://evil.test/"), "url"),
        (lambda p: p["groups"].pop(), "groups"),
        (lambda p: p["groups"][0].__setitem__("extra", "x"), "unexpected extra"),
        (lambda p: p["groups"][0].__setitem__("label", "Other"), "expected id"),
        (lambda p: p["cards"][0].__setitem__("extra", "x"), "unexpected extra"),
        (lambda p: p["cards"][0].__setitem__("group", "unknown"), "unknown group"),
        (lambda p: p["cards"][0].__setitem__("name", "  "), "non-empty"),
        (lambda p: p["cards"][0].__setitem__("fee", "1.5"), "whole-peso"),
        (lambda p: p["cards"][0].__setitem__("fee", "50001"), "between 0 and 50000"),
        (lambda p: p["cards"][0].__setitem__("fee", "-1"), "whole-peso"),
        (lambda p: p["cards"][0].__setitem__("cat", "0.0"), "greater than 0"),
        (lambda p: p["cards"][0].__setitem__("cat", "5000.1"), "at most 5000"),
        (lambda p: p["cards"][0].__setitem__("cat", "30.55"), "at most one decimal"),
        (lambda p: p["cards"][0].__setitem__("cat", "NaN"), "at most one decimal"),
        (lambda p: p["cards"][0].__setitem__("url", "ftp://example.test/x"), "http"),
        (
            lambda p: p["cards"][0].__setitem__("url", "https://user:pass@example.test/x"),
            "credentials",
        ),
        (
            lambda p: p["cards"][0].__setitem__("url", "https://example.test/a b"),
            "without spaces",
        ),
        (
            lambda p: p["cards"][1].__setitem__("name", p["cards"][0]["name"]),
            "repeated card",
        ),
        (
            lambda p: p.__setitem__(
                "cards", [card for card in p["cards"] if card["group"] != "gold"]
            ),
            "every card group must have at least one card",
        ),
        (lambda p: p.__setitem__("cards", []), "at least one card"),
        (lambda p: p["cards"].reverse(), "canonical group order"),
        (lambda p: p.__setitem__("data_month", "2026-13-01"), "data_month"),
    ],
)
def test_check_public_cards_rejects_invalid_contract(
    tmp_path: Path,
    mutation: Any,
    fragment: str,
) -> None:
    payload = _cards_payload(month=_month(_today(), 1))
    mutation(payload)
    result = _invoke_check(tmp_path, payload)
    assert result.exit_code == 1
    assert fragment in result.output


def test_check_public_cards_rejects_dates(tmp_path: Path) -> None:
    future = _cards_payload(month=_month(_today(), -1))
    result = _invoke_check(tmp_path, future)
    assert result.exit_code == 1
    assert "future" in result.output

    old = _cards_payload(month=_month(_today(), 25))
    result_old = _invoke_check(tmp_path, old)
    assert result_old.exit_code == 1
    assert "older than 24 months" in result_old.output

    current = _cards_payload(month=_month(_today(), 0))
    older = _cards_payload(month=_month(_today(), 1))
    result_back = _invoke_check(tmp_path, older, current)
    assert result_back.exit_code == 1
    assert "older than current" in result_back.output


def test_check_public_cards_rejects_damaged_json_and_symlink(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    valid = _cards_payload(month=month)
    new = _write_json(tmp_path / "new.json", valid)

    duplicate = tmp_path / "duplicate.json"
    text = new.read_text(encoding="utf-8")
    duplicate.write_text(
        text.replace(
            '"source": "Banco de México",', '"source": "x", "source": "Banco de México",', 1
        ),
        encoding="utf-8",
    )
    result_dup = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tarjetas", "--new", str(duplicate)],
    )
    assert result_dup.exit_code == 1
    assert "duplicate key" in result_dup.output

    nan = tmp_path / "nan.json"
    nan.write_text(text.replace('"fee": "100"', '"fee": NaN', 1), encoding="utf-8")
    result_nan = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tarjetas", "--new", str(nan)],
    )
    assert result_nan.exit_code == 1
    assert "non-finite" in result_nan.output

    broken = tmp_path / "broken.json"
    broken.write_bytes(b"{not json")
    result_broken = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tarjetas", "--new", str(broken)],
    )
    assert result_broken.exit_code == 1
    assert "not valid JSON" in result_broken.output

    overlong = copy.deepcopy(valid)
    overlong["cards"][0]["name"] = "x" * 1_000_000
    overlong_path = _write_json(tmp_path / "overlong.json", overlong)
    result_long = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tarjetas", "--new", str(overlong_path)],
    )
    assert result_long.exit_code == 1
    assert "1 MB" in result_long.output

    link = tmp_path / "link.json"
    try:
        link.symlink_to(new)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available")
    result_link = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tarjetas", "--new", str(link)],
    )
    assert result_link.exit_code == 1
    assert "symlink" in result_link.output


def test_check_public_cards_count_thresholds(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    current = _cards_payload(month=month, per_group=4)
    too_small_group = copy.deepcopy(current)
    gold_cards = [card for card in too_small_group["cards"] if card["group"] == "gold"]
    for card in gold_cards[1:]:
        too_small_group["cards"].remove(card)
    result_group = _invoke_check(tmp_path, too_small_group, current)
    assert result_group.exit_code == 1
    assert "60%" in result_group.output

    current_three = _cards_payload(month=month, per_group=3)
    small_total = _cards_payload(month=month, per_group=2)
    result_total = _invoke_check(tmp_path, small_total, current_three)
    assert result_total.exit_code == 1
    assert "75%" in result_total.output


def test_check_public_cards_same_month_change_threshold(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    current = _cards_payload(month=month, generado=_today() - timedelta(days=1))
    new = copy.deepcopy(current)
    new["generado"] = _today().isoformat()
    for card in new["cards"][:4]:
        card["cat"] = _cat(50)
    failed = _invoke_check(tmp_path, new, current)
    assert failed.exit_code == 1
    assert "30%" in failed.output

    allowed = copy.deepcopy(current)
    for card in allowed["cards"][:3]:
        card["fee"] = "9999"
    passed = _invoke_check(tmp_path, allowed, current)
    assert passed.exit_code == 0, passed.output


def test_check_public_cards_newer_month_median_and_retention(tmp_path: Path) -> None:
    current = _cards_payload(month=_month(_today(), 1), per_group=2)
    new_month = _month(_today(), 0)
    median_bad = _cards_payload(month=new_month, per_group=2)
    for card in median_bad["cards"]:
        card["cat"] = _cat(80)
    failed_median = _invoke_check(tmp_path, median_bad, current)
    assert failed_median.exit_code == 1
    assert "median" in failed_median.output

    current_four = _cards_payload(month=_month(_today(), 1), per_group=4)
    retention_bad = _cards_payload(month=new_month, per_group=3)
    for group in CARD_GROUP_IDS:
        group_cards = [card for card in retention_bad["cards"] if card["group"] == group]
        for position, card in enumerate(group_cards[1:], start=2):
            card["name"] = f"new {group} card {position}"
    failed_retention = _invoke_check(tmp_path, retention_bad, current_four)
    assert failed_retention.exit_code == 1
    assert "50%" in failed_retention.output

    allowed = _cards_payload(month=new_month, per_group=2)
    for card in allowed["cards"]:
        card["cat"] = _cat(31)
    passed = _invoke_check(tmp_path, allowed, current)
    assert passed.exit_code == 0, passed.output


def _history_entry(index: int) -> dict[str, str]:
    return {
        "detectado": _today().isoformat(),
        "data_month": _month(_today(), 1).isoformat(),
        "group": "gold",
        "name": f"card {index}",
        "campo": "cat",
        "antes": "30",
        "ahora": "31",
    }


def test_apply_public_cards_writes_history_and_keeps_newest_500(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    current = _cards_payload(month=month, generado=_today() - timedelta(days=1))
    target = _write_json(tmp_path / "tarjetas.json", current)
    history = _write_json(
        tmp_path / "cambios-tarjetas.json",
        [_history_entry(index) for index in range(MAX_CARD_CHANGES - 1)],
    )
    new = copy.deepcopy(current)
    new["generado"] = _today().isoformat()
    new["cards"][0]["fee"] = "250"
    new["cards"][1]["cat"] = _cat(60)
    new_path = _write_json(tmp_path / "new.json", new)
    assert apply_public_cards_update(new_path, target, history, today=_today())
    payload = json.loads(target.read_text(encoding="utf-8"))
    assert payload["cards"][0]["fee"] == "250"
    entries = json.loads(history.read_text(encoding="utf-8"))
    assert len(entries) == MAX_CARD_CHANGES
    assert entries[0] == _history_entry(1)
    assert [entry["campo"] for entry in entries[-2:]] == ["fee", "cat"]
    assert entries[-2]["antes"] == "100"
    assert entries[-2]["ahora"] == "250"
    assert entries[-2]["detectado"] == _today().isoformat()
    validate_cards_history(entries, label="history")


def test_apply_public_cards_skips_equal_content_except_generado_and_creates_history(
    tmp_path: Path,
) -> None:
    month = _month(_today(), 1)
    current = _cards_payload(month=month, generado=_today() - timedelta(days=1))
    target = _write_json(tmp_path / "tarjetas.json", current)
    history = _write_json(tmp_path / "cambios-tarjetas.json", [_history_entry(0)])
    new = copy.deepcopy(current)
    new["generado"] = _today().isoformat()
    new_path = _write_json(tmp_path / "new.json", new)
    history_before = history.read_bytes()
    target_before = target.read_bytes()
    assert not apply_public_cards_update(new_path, target, history, today=_today())
    assert target.read_bytes() == target_before
    assert history.read_bytes() == history_before

    fresh_target = tmp_path / "fresh" / "tarjetas.json"
    fresh_history = tmp_path / "fresh" / "cambios-tarjetas.json"
    assert apply_public_cards_update(new_path, fresh_target, fresh_history, today=_today())
    assert fresh_target.read_bytes() == new_path.read_bytes()
    assert json.loads(fresh_history.read_text(encoding="utf-8")) == []


def test_apply_public_cards_rejects_damaged_history(tmp_path: Path) -> None:
    month = _month(_today(), 1)
    current = _cards_payload(month=month)
    target = _write_json(tmp_path / "tarjetas.json", current)
    new = copy.deepcopy(current)
    new["cards"][0]["fee"] = "999"
    new_path = _write_json(tmp_path / "new.json", new)
    history = _write_json(
        tmp_path / "cambios-tarjetas.json",
        [{"...": "bad"}],
    )
    with pytest.raises(Exception) as error:
        apply_public_cards_update(new_path, target, history, today=_today())
    assert "invalid keys" in str(error.value)


class _FakeCardsClient:
    calls: ClassVar[list[tuple[str, int | None]]] = []
    payloads: ClassVar[dict[str, tuple[bytes, str]]] = {}
    failures: ClassVar[dict[str, Exception]] = {}
    init_kwargs: ClassVar[dict[str, object]] = {}
    slept: ClassVar[list[float]] = []

    def __init__(self, **kwargs: object) -> None:
        type(self).init_kwargs = dict(kwargs)

    def __enter__(self) -> _FakeCardsClient:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def retrieve(
        self,
        url: str,
        *,
        authorize: Any,
        max_bytes: int | None = None,
    ) -> DownloadedArtifact:
        authorize(url)
        type(self).calls.append((url, max_bytes))
        filename = url.rsplit("/", 1)[-1]
        decoded = next(name for name in CARD_PDF_FILENAMES if quote(name, safe="") == filename)
        if decoded in type(self).failures:
            raise type(self).failures[decoded]
        content, content_type = type(self).payloads[decoded]
        return DownloadedArtifact(url=url, content=content, content_type=content_type)


def _setup_fake_client(monkeypatch: pytest.MonkeyPatch) -> type[_FakeCardsClient]:
    _FakeCardsClient.calls = []
    _FakeCardsClient.failures = {}
    _FakeCardsClient.init_kwargs = {}
    _FakeCardsClient.payloads = {
        name: (b"%PDF-1.4\n%fake\n", "application/pdf") for name in CARD_PDF_FILENAMES
    }
    slept: list[float] = []
    monkeypatch.setattr(cli, "HttpArtifactClient", _FakeCardsClient)
    monkeypatch.setattr(time, "sleep", slept.append)
    _FakeCardsClient.slept = slept
    return _FakeCardsClient


def test_download_banxico_cards_happy_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = _setup_fake_client(monkeypatch)
    output = tmp_path / "cards"
    result = runner.invoke(
        cli.app,
        ["download-banxico-cards", "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    assert client.init_kwargs == {"max_bytes": cards_download.MAX_CARD_PDF_BYTES}
    assert sorted(path.name for path in output.iterdir()) == sorted(CARD_PDF_FILENAMES)
    assert len(client.calls) == 6
    assert all(max_bytes == 5_000_000 for _, max_bytes in client.calls)
    expected_urls = [
        "https://www.banxico.org.mx/tarjetascat/" + quote(name, safe="")
        for name in CARD_PDF_FILENAMES
    ]
    assert [url for url, _ in client.calls] == expected_urls
    assert "TarjetasCl%C3%A1sicas4500.pdf" in expected_urls[0]
    assert client.slept == [1.5] * 5
    assert (output / "TarjetasClásicas8001_15000.pdf").is_file()


@pytest.mark.parametrize("failure", ["bad_type", "not_pdf", "too_large", "network"])
def test_download_banxico_cards_failure_leaves_no_partial_folder(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    failure: str,
) -> None:
    client = _setup_fake_client(monkeypatch)
    target_name = CARD_PDF_FILENAMES[2]
    if failure == "bad_type":
        client.payloads[target_name] = (b"%PDF-1.4\n", "text/html")
    elif failure == "not_pdf":
        client.payloads[target_name] = (b"<html>oops</html>", "application/pdf")
    elif failure == "too_large":
        client.payloads[target_name] = (
            b"%PDF-" + b"x" * (cards_download.MAX_CARD_PDF_BYTES + 1),
            "application/pdf",
        )
    else:
        client.failures[target_name] = RuntimeError("network down")
    output = tmp_path / "cards"
    result = runner.invoke(
        cli.app,
        ["download-banxico-cards", "--output", str(output)],
    )
    assert result.exit_code == 1
    assert not output.exists()
    assert "download failed" in result.output
    if failure == "network":
        assert "network down" in result.output


def test_download_banxico_cards_keeps_existing_folder_on_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client = _setup_fake_client(monkeypatch)
    client.failures[CARD_PDF_FILENAMES[0]] = RuntimeError("boom")
    output = tmp_path / "cards"
    output.mkdir()
    sentinel = output / "old.pdf"
    sentinel.write_bytes(b"old")
    result = runner.invoke(
        cli.app,
        ["download-banxico-cards", "--output", str(output)],
    )
    assert result.exit_code == 1
    assert sentinel.read_bytes() == b"old"
    assert sorted(path.name for path in output.iterdir()) == ["old.pdf"]


def test_banxico_cards_download_authorization_rejects_untrusted_urls() -> None:
    assert cards_download.authorize_banxico_cards_url(
        "https://www.banxico.org.mx/tarjetascat/TarjetasOro.pdf"
    )
    for url in (
        "http://www.banxico.org.mx/tarjetascat/TarjetasOro.pdf",
        "https://evil.test/tarjetascat/TarjetasOro.pdf",
        "https://www.banxico.org.mx/other/TarjetasOro.pdf",
        "https://user:pass@www.banxico.org.mx/tarjetascat/TarjetasOro.pdf",
    ):
        with pytest.raises(cards_download.CardsDownloadError):
            cards_download.authorize_banxico_cards_url(url)


def _workflow() -> tuple[str, Any]:
    text = (REPO_ROOT / ".github" / "workflows" / "read-banxico-cards.yml").read_text(
        encoding="utf-8"
    )
    return text, yaml.safe_load(text)


def test_read_banxico_cards_workflow_contract() -> None:
    text, workflow = _workflow()
    trigger = workflow.get("on", workflow.get(True))
    publish_input = trigger["workflow_dispatch"]["inputs"]["publish"]
    assert publish_input["type"] == "boolean"
    assert publish_input["default"] is False
    assert set(trigger["workflow_dispatch"]["inputs"]) == {"publish", "accept_revisions"}
    assert trigger["workflow_dispatch"]["inputs"]["accept_revisions"]["default"] is False
    assert trigger["schedule"] == [{"cron": "23 15 * * 3"}]
    assert workflow["permissions"] == {}
    assert workflow["concurrency"] == {
        "group": "public-data",
        "cancel-in-progress": False,
    }
    read = workflow["jobs"]["read"]
    publish = workflow["jobs"]["publish"]
    assert publish["needs"] == "read"
    assert publish["permissions"] == {"contents": "write"}
    assert read.get("permissions") in (None, {"contents": "read"})
    assert "github.ref == 'refs/heads/main'" in read["if"]
    assert "github.event.repository.fork == false" in read["if"]
    assert "vars.AUTO_CARDS == 'on'" in read["if"]
    assert "github.ref == 'refs/heads/main'" in publish["if"]
    assert "github.event.repository.fork == false" in publish["if"]
    assert "vars.AUTO_CARDS == 'on'" in publish["if"]
    assert "inputs.publish" in publish["if"]
    assert "secrets" not in text.lower()
    assert text.count("github.token") == 1
    assert "pull_request" not in text
    for match in re.finditer(r"uses:\s*([^\s#]+)", text):
        assert re.search(r"@[0-9a-f]{40}$", match.group(1)), match.group(1)
    uses = re.findall(r"uses:\s*([^\s#]+)", text)
    assert uses == [
        "actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd",
        "astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9",
        "actions/upload-artifact@ea165f8d65b6e75b540449e92b4886f43607fa02",
        "actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd",
        "astral-sh/setup-uv@c771a70e6277c0a99b617c7a806ffedaca235ff9",
        "actions/download-artifact@d3f86a106a0bac45b974a628896c90dbdf5c8093",
    ]
    for job in (read, publish):
        for step in job["steps"]:
            if "run" in step:
                assert "${{" not in step["run"]
    read_commands = "\n".join(step.get("run", "") for step in read["steps"])
    assert "mbm download-banxico-cards --output cards" in read_commands
    assert "mbm read-banxico-cards --files cards --output tarjetas.csv" in read_commands
    assert "mbm export-public-cards --cards tarjetas.csv --output tarjetas.json" in read_commands
    uploads = [step for step in read["steps"] if step.get("uses", "").startswith("actions/upload")]
    assert uploads[0]["with"]["name"] == "banxico-cards"
    assert uploads[0]["with"]["path"] == "tarjetas.json"
    downloads = [
        step for step in publish["steps"] if step.get("uses", "").startswith("actions/download")
    ]
    assert downloads[0]["with"]["name"] == "banxico-cards"
    publish_step = next(
        step for step in publish["steps"] if "publish_public_data.sh" in step.get("run", "")
    )
    assert publish_step["env"] == {
        "GITHUB_TOKEN": "${{ github.token }}",
        "ACCEPT_REVISIONS": "${{ inputs.accept_revisions || false }}",
    }
    assert "scripts/publish_public_data.sh tarjetas artifact/tarjetas.json" in publish_step["run"]


def _git(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )


def _script_env() -> dict[str, str]:
    env = os.environ.copy()
    python_path = str(REPO_ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{python_path}{os.pathsep}{existing}" if existing else python_path
    env["PYTHON"] = Path(sys.executable).as_posix()
    env["NO_COLOR"] = "1"
    env.pop("GITHUB_TOKEN", None)
    mbm_executable = Path(sys.executable).with_name("mbm.exe" if os.name == "nt" else "mbm")
    if mbm_executable.is_file():
        env["MBM_BIN"] = mbm_executable.as_posix()
    else:
        env.pop("MBM_BIN", None)
    return env


def _run_publish_tarjetas(
    new_file: Path,
    remote: Path,
) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(
        [
            BASH,
            (REPO_ROOT / "scripts" / "publish_public_data.sh").as_posix(),
            "tarjetas",
            new_file.as_posix(),
            remote.as_posix(),
        ],
        cwd=REPO_ROOT,
        env=_script_env(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )


@pytest.mark.skipif(BASH is None, reason="bash is not installed")
def test_publish_script_tarjetas_history_and_no_empty_commit(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "--quiet", str(remote))
    month = _month(_today(), 1)
    current = _cards_payload(month=month, generado=_today() - timedelta(days=3))
    first = _write_json(tmp_path / "first.json", current)
    first_run = _run_publish_tarjetas(first, remote)
    assert first_run.returncode == 0, first_run.stdout + first_run.stderr
    files = set(_git("-C", str(remote), "ls-tree", "-r", "--name-only", "datos").stdout.split())
    assert files == {"README.md", "tarjetas.json", "cambios-tarjetas.json"}
    readme = _git("-C", str(remote), "show", "datos:README.md").stdout
    assert "tarjetas.json" in readme
    assert "cambios-tarjetas.json" in readme
    assert _git("-C", str(remote), "show", "datos:cambios-tarjetas.json").stdout.strip() == "[]"

    changed = copy.deepcopy(current)
    changed["generado"] = (_today() - timedelta(days=1)).isoformat()
    changed["cards"][0]["fee"] = "777"
    second = _write_json(tmp_path / "second.json", changed)
    second_run = _run_publish_tarjetas(second, remote)
    assert second_run.returncode == 0, second_run.stdout + second_run.stderr
    assert _git("-C", str(remote), "rev-list", "--count", "datos").stdout.strip() == "2"
    assert _git("-C", str(remote), "show", "datos:tarjetas.json").stdout == second.read_text(
        encoding="utf-8"
    )
    changes = json.loads(_git("-C", str(remote), "show", "datos:cambios-tarjetas.json").stdout)
    assert len(changes) == 1
    assert changes[0]["campo"] == "fee"
    assert changes[0]["antes"] == "100"
    assert changes[0]["ahora"] == "777"
    assert changes[0]["detectado"] == _today().isoformat()

    same = copy.deepcopy(changed)
    same["generado"] = _today().isoformat()
    third = _write_json(tmp_path / "third.json", same)
    tip_before = _git("-C", str(remote), "rev-parse", "datos").stdout.strip()
    third_run = _run_publish_tarjetas(third, remote)
    assert third_run.returncode == 0, third_run.stdout + third_run.stderr
    assert _git("-C", str(remote), "rev-parse", "datos").stdout.strip() == tip_before
    assert "no change" in third_run.stdout
    assert _git("-C", str(remote), "show", "datos:tarjetas.json").stdout == second.read_text(
        encoding="utf-8"
    )


def test_check_public_cards_revisions_and_older_file(tmp_path: Path) -> None:
    current = _cards_payload(month=_month(_today(), 1))
    new = copy.deepcopy(current)
    for card in new["cards"]:
        card["name"] = f"Nueva {card['name']}"
    new["data_month"] = _month(_today()).isoformat()
    new_path = _write_json(tmp_path / "new.json", new)
    current_path = _write_json(tmp_path / "current.json", current)
    with pytest.raises(PublicDataError, match="must remain present"):
        check_cards_file(new_path, current_path, today=_today())
    check_cards_file(new_path, current_path, today=_today(), accept_revisions=True)

    new["generado"] = (date.fromisoformat(current["generado"]) - timedelta(days=1)).isoformat()
    _write_json(new_path, new)
    with pytest.raises(PublicDataError, match="before the current file"):
        check_cards_file(new_path, current_path, today=_today(), accept_revisions=True)
