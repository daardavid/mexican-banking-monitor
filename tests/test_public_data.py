from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from mx_bank_monitor import cli
from mx_bank_monitor.domain.savings_rates import mexico_city_date
from mx_bank_monitor.ingestion.public_data import (
    BANXICO_FUENTE,
    BANXICO_SERIES_IDS,
    BANXICO_URLS,
    validate_banxico_payload,
    validate_rates_payload,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_FIXTURE = REPO_ROOT / "tests" / "fixtures" / "banxico" / "banxico_sie_real_sample.json"
BASH = shutil.which("bash")
runner = CliRunner()


def _today() -> date:
    return mexico_city_date(datetime.now(UTC))


def _banxico_response(
    *,
    udi: list[tuple[date, str]],
    inpc: list[tuple[date, str]],
    cetes: list[tuple[date, str]],
) -> bytes:
    def rows(items: list[tuple[date, str]]) -> list[dict[str, str]]:
        return [
            {"fecha": f"{day.day:02d}/{day.month:02d}/{day.year}", "dato": value}
            for day, value in items
        ]

    payload = {
        "bmx": {
            "series": [
                {"idSerie": "SP68257", "titulo": "Valor de UDIS", "datos": rows(udi)},
                {"idSerie": "SP1", "titulo": "Precios al Consumidor (INPC)", "datos": rows(inpc)},
                {"idSerie": "SF43936", "titulo": "CETES 28 días", "datos": rows(cetes)},
            ]
        }
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _series_rows(points: list[tuple[date, str]]) -> list[dict[str, str]]:
    return [{"fecha": day.isoformat(), "valor": value} for day, value in points]


def _banxico_doc(
    today: date,
    *,
    leido_en: date | None = None,
    udi_points: list[tuple[date, str]] | None = None,
    cetes_points: list[tuple[date, str]] | None = None,
    inflation_points: list[tuple[date, str]] | None = None,
) -> dict[str, object]:
    selected_leido = today if leido_en is None else leido_en
    if udi_points is None:
        udi_points = [
            (
                today + timedelta(days=offset),
                format(Decimal("9.000000") + Decimal("0.000100") * index, "f"),
            )
            for index, offset in enumerate(range(-5, 3))
        ]
    if cetes_points is None:
        cetes_points = [
            (today - timedelta(days=10), "6.35"),
            (today - timedelta(days=3), "6.40"),
        ]
    if inflation_points is None:
        first_month = today.replace(day=1)
        previous = (first_month - timedelta(days=1)).replace(day=1)
        earlier = (previous - timedelta(days=1)).replace(day=1)
        inflation_points = [(earlier, "3.88"), (previous, "3.90")]
    return {
        "fuente": BANXICO_FUENTE,
        "leido_en": selected_leido.isoformat(),
        "sha256": "a" * 64,
        "series": {
            "udi": {
                "id": BANXICO_SERIES_IDS["udi"],
                "titulo": "Valor de UDIS",
                "url": BANXICO_URLS["udi"],
                "datos": _series_rows(udi_points),
            },
            "cetes": {
                "id": BANXICO_SERIES_IDS["cetes"],
                "titulo": "CETES 28 días",
                "url": BANXICO_URLS["cetes"],
                "datos": _series_rows(cetes_points),
            },
            "inflacion": {
                "id": BANXICO_SERIES_IDS["inflacion"],
                "titulo": "INPC",
                "url": BANXICO_URLS["inflacion"],
                "datos": _series_rows(inflation_points),
            },
        },
    }


def _rates_doc(today: date) -> dict[str, object]:
    reading = today - timedelta(days=1)
    return {
        "generado": reading.isoformat(),
        "tasas": [
            {
                "id": "klar_demo_30",
                "institucion": "Klar",
                "tipo": "sofipo",
                "producto": "Inversión Demo 30 días",
                "tasa_anual_pct": "7.50",
                "tipo_tasa": "fija",
                "plazo_dias": 30,
                "condiciones": "Tasa fija demo.",
                "monto_minimo_mxn": "100",
                "monto_maximo_mxn": None,
                "gat_nominal_pct": "7.76",
                "url": "https://www.klar.mx/inversion",
                "leida_el": reading.isoformat(),
                "vence_el": (reading + timedelta(days=5)).isoformat(),
            }
        ],
        "solo_enlace": [
            {
                "institucion": "Nu",
                "producto": "Cajita Demo",
                "url": "https://nubank.com.mx/cuenta/rendimientos/",
                "motivo": "link_only",
            }
        ],
    }


def _rates_with_cita(today: date) -> dict[str, object]:
    payload = _rates_doc(today)
    for rate in payload["tasas"]:  # type: ignore[union-attr]
        rate["cita"] = "Tasa fija demo."
    return payload


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def test_export_public_banxico_fixture_matches_site_contract(tmp_path: Path) -> None:
    output = tmp_path / "banxico.json"
    result = runner.invoke(
        cli.app,
        [
            "export-public-banxico",
            "--response",
            str(REAL_FIXTURE),
            "--read-on",
            "2026-12-27",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert list(payload) == ["fuente", "leido_en", "sha256", "series"]
    assert payload["fuente"] == "Banco de México"
    assert payload["leido_en"] == "2026-12-27"
    assert payload["sha256"] == hashlib.sha256(REAL_FIXTURE.read_bytes()).hexdigest()
    assert list(payload["series"]) == ["udi", "cetes", "inflacion"]
    for key, series in payload["series"].items():
        assert list(series) == ["id", "titulo", "url", "datos"]
        assert series["id"] == BANXICO_SERIES_IDS[key]
        assert series["url"] == BANXICO_URLS[key]
    assert payload["series"]["udi"]["datos"] == [
        {"fecha": "2026-12-26", "valor": "8.994510"}
    ]
    assert payload["series"]["cetes"]["datos"] == [
        {"fecha": "2022-01-06", "valor": "5.51"},
        {"fecha": "2026-12-24", "valor": "6.35"},
    ]
    assert payload["series"]["inflacion"]["datos"] == [
        {"fecha": "2022-01-01", "valor": "7.07"},
        {"fecha": "2026-11-01", "valor": "3.88"},
    ]
    assert output.read_text(encoding="utf-8").endswith("\n")
    validate_banxico_payload(payload, label="test fixture output")


def test_export_public_banxico_window_rounding_and_gaps(tmp_path: Path) -> None:
    read_on = date(2026, 12, 27)
    start = read_on - timedelta(days=60)
    response = _banxico_response(
        udi=[
            (start - timedelta(days=1), "8.800000"),
            (start, "8.900000"),
            (date(2026, 12, 27), "8.990000"),
            (date(2026, 12, 30), "N/E"),
            (date(2026, 12, 31), "9.020000"),
        ],
        inpc=[
            (date(2021, 1, 1), "100.000"),
            (date(2021, 2, 1), "100.000"),
            (date(2022, 1, 1), "100.125"),
            (date(2022, 2, 1), "100.135"),
            (date(2020, 1, 1), "90.000"),
        ],
        cetes=[
            (date(2021, 12, 30), "5.00"),
            (date(2022, 1, 6), "5.51"),
            (date(2026, 12, 24), "6.35"),
        ],
    )
    response_path = tmp_path / "response.json"
    response_path.write_bytes(response)
    output = tmp_path / "banxico.json"
    result = runner.invoke(
        cli.app,
        [
            "export-public-banxico",
            "--response",
            str(response_path),
            "--read-on",
            read_on.isoformat(),
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["series"]["udi"]["datos"] == [
        {"fecha": start.isoformat(), "valor": "8.900000"},
        {"fecha": "2026-12-27", "valor": "8.990000"},
        {"fecha": "2026-12-31", "valor": "9.020000"},
    ]
    assert payload["series"]["cetes"]["datos"] == [
        {"fecha": "2022-01-06", "valor": "5.51"},
        {"fecha": "2026-12-24", "valor": "6.35"},
    ]
    assert payload["series"]["inflacion"]["datos"] == [
        {"fecha": "2022-01-01", "valor": "0.12"},
        {"fecha": "2022-02-01", "valor": "0.14"},
    ]


def test_export_public_banxico_writes_nothing_on_error(tmp_path: Path) -> None:
    output = tmp_path / "banxico.json"
    output.write_text("keep me\n", encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"{not json")
    result = runner.invoke(
        cli.app,
        [
            "export-public-banxico",
            "--response",
            str(bad),
            "--read-on",
            "2026-12-27",
            "--output",
            str(output),
        ],
    )
    assert result.exit_code == 1
    assert output.read_text(encoding="utf-8") == "keep me\n"

    future = runner.invoke(
        cli.app,
        [
            "export-public-banxico",
            "--response",
            str(REAL_FIXTURE),
            "--read-on",
            "2099-01-01",
            "--output",
            str(tmp_path / "none.json"),
        ],
    )
    assert future.exit_code == 1
    assert "future" in future.output
    assert not (tmp_path / "none.json").exists()


def test_export_public_rates_removes_cita_and_writes_atomically(tmp_path: Path) -> None:
    today = _today()
    rates_path = _write_json(tmp_path / "rates.json", _rates_with_cita(today))
    output = tmp_path / "tasas.json"
    result = runner.invoke(
        cli.app,
        ["export-public-rates", "--rates", str(rates_path), "--output", str(output)],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert list(payload) == ["generado", "tasas", "solo_enlace"]
    assert list(payload["tasas"][0]) == [
        "id",
        "institucion",
        "tipo",
        "producto",
        "tasa_anual_pct",
        "tipo_tasa",
        "plazo_dias",
        "condiciones",
        "monto_minimo_mxn",
        "monto_maximo_mxn",
        "gat_nominal_pct",
        "url",
        "leida_el",
        "vence_el",
    ]
    assert "cita" not in payload["tasas"][0]
    assert validate_rates_payload(
        payload, require_cita=False, official_domains=None, label="export"
    ).generado == today - timedelta(days=1)

    output.write_text("keep me\n", encoding="utf-8")
    no_cita = _rates_doc(today)
    bad_path = _write_json(tmp_path / "bad-rates.json", no_cita)
    failed = runner.invoke(
        cli.app,
        ["export-public-rates", "--rates", str(bad_path), "--output", str(output)],
    )
    assert failed.exit_code == 1
    assert output.read_text(encoding="utf-8") == "keep me\n"


def test_check_public_data_tasas_accepts_valid_and_compares_read_date(tmp_path: Path) -> None:
    today = _today()
    current = _write_json(tmp_path / "current.json", _rates_doc(today))
    new = _write_json(tmp_path / "new.json", _rates_doc(today))
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tasas", "--new", str(new), "--current", str(current)],
    )
    assert result.exit_code == 0, result.output
    older_payload = _rates_doc(today)
    older_payload["generado"] = (today - timedelta(days=2)).isoformat()
    older_payload["tasas"][0]["leida_el"] = older_payload["generado"]  # type: ignore[index]
    older = _write_json(tmp_path / "older.json", older_payload)
    failed = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tasas", "--new", str(older), "--current", str(current)],
    )
    assert failed.exit_code == 1
    assert "older" in failed.output


@pytest.mark.parametrize(
    ("mutation", "fragment"),
    [
        (lambda p, t: p["tasas"][0].__setitem__("cita", "x"), "invalid keys"),
        (lambda p, t: p["tasas"][0].__setitem__("tasa_anual_pct", "0"), "0 < rate"),
        (lambda p, t: p["tasas"][0].__setitem__("tasa_anual_pct", "20.01"), "0 < rate"),
        (lambda p, t: p["tasas"][0].__setitem__("tasa_anual_pct", 7.5), "exact decimal"),
        (
            lambda p, t: p["tasas"][0].__setitem__(
                "vence_el", (t + timedelta(days=11)).isoformat()
            ),
            "at most 10 days",
        ),
        (
            lambda p, t: p["tasas"][0].__setitem__(
                "vence_el", (t - timedelta(days=2)).isoformat()
            ),
            "before leida_el",
        ),
        (
            lambda p, t: p["tasas"][0].__setitem__("url", "http://www.klar.mx/inversion"),
            "https",
        ),
        (
            lambda p, t: p["tasas"][0].__setitem__("url", "https://evil.test/inversion"),
            "official domains",
        ),
        (
            lambda p, t: p["tasas"][0].__setitem__("institucion", "Desconocido"),
            "not configured",
        ),
        (
            lambda p, t: p.__setitem__("generado", (t + timedelta(days=1)).isoformat()),
            "future",
        ),
        (
            lambda p, t: p["tasas"][0].__setitem__("leida_el", (t + timedelta(days=1)).isoformat()),
            "after generado",
        ),
        (
            lambda p, t: p["tasas"].append(copy.deepcopy(p["tasas"][0])),
            "duplicate id",
        ),
        (
            lambda p, t: p["solo_enlace"][0].__setitem__("url", "https://evil.test/x"),
            "official domains",
        ),
        (lambda p, t: p["tasas"][0].__setitem__("tipo", "otro"), "tipo"),
        (lambda p, t: p["tasas"][0].__setitem__("tipo_tasa", "rara"), "tipo_tasa"),
        (lambda p, t: p["tasas"][0].__setitem__("plazo_dias", 0), "plazo_dias"),
    ],
)
def test_check_public_data_tasas_rejects_invalid_contract(
    tmp_path: Path, mutation: object, fragment: str
) -> None:
    today = _today()
    payload = _rates_doc(today)
    mutation(payload, today)  # type: ignore[operator]
    new = _write_json(tmp_path / "new.json", payload)
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tasas", "--new", str(new)],
    )
    assert result.exit_code == 1
    assert fragment in result.output


def test_check_public_data_tasas_size_limit(tmp_path: Path) -> None:
    today = _today()
    payload = _rates_doc(today)
    payload["solo_enlace"][0]["motivo"] = "x" * 1_000_000  # type: ignore[index]
    new = _write_json(tmp_path / "new.json", payload)
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tasas", "--new", str(new)],
    )
    assert result.exit_code == 1
    assert "1 MB" in result.output


def test_check_public_data_banxico_accepts_valid_and_compares_current(tmp_path: Path) -> None:
    today = _today()
    new = _write_json(tmp_path / "banxico.json", _banxico_doc(today, leido_en=today))
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(new)],
    )
    assert result.exit_code == 0, result.output

    current = _write_json(
        tmp_path / "current.json",
        _banxico_doc(today, leido_en=today - timedelta(days=1)),
    )
    accepted = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(new), "--current", str(current)],
    )
    assert accepted.exit_code == 0, accepted.output

    older = _write_json(
        tmp_path / "older.json",
        _banxico_doc(today, leido_en=today - timedelta(days=2)),
    )
    failed = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(older), "--current", str(current)],
    )
    assert failed.exit_code == 1
    assert "older" in failed.output


@pytest.mark.parametrize(
    ("mutation", "fragment"),
    [
        (lambda p, t: p.__setitem__("fuente", "Otra"), "fuente"),
        (lambda p, t: p.__setitem__("sha256", "abc"), "sha256"),
        (lambda p, t: p["series"]["udi"].__setitem__("id", "SP0"), "id"),
        (lambda p, t: p["series"]["udi"].__setitem__("url", "https://evil.test/"), "url"),
        (
            lambda p, t: p["series"]["inflacion"]["datos"][0].__setitem__("valor", "3.8"),
            "two decimals",
        ),
        (
            lambda p, t: p["series"]["udi"]["datos"][0].__setitem__("valor", "0"),
            "positive",
        ),
        (
            lambda p, t: p["series"]["cetes"]["datos"].reverse(),
            "strictly increasing",
        ),
        (
            lambda p, t: p["series"]["inflacion"]["datos"][0].__setitem__(
                "fecha", "2026-11-02"
            ),
            "first of month",
        ),
        (
            lambda p, t: p.__setitem__("leido_en", (t + timedelta(days=1)).isoformat()),
            "future",
        ),
        (
            lambda p, t: p["series"]["udi"].__setitem__(
                "titulo", "x" * 1_000_000
            ),
            "1 MB",
        ),
    ],
)
def test_check_public_data_banxico_rejects_invalid_contract(
    tmp_path: Path, mutation: object, fragment: str
) -> None:
    today = _today()
    payload = _banxico_doc(today)
    mutation(payload, today)  # type: ignore[operator]
    new = _write_json(tmp_path / "banxico.json", payload)
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(new)],
    )
    assert result.exit_code == 1
    assert fragment in result.output


def test_check_public_data_banxico_rejects_udi_not_covering_today(tmp_path: Path) -> None:
    today = _today()
    old_udi = [
        (
            today - timedelta(days=offset),
            format(Decimal("9.000000") + Decimal("0.000100") * offset, "f"),
        )
        for offset in range(5, 0, -1)
    ]
    new = _write_json(tmp_path / "banxico.json", _banxico_doc(today, udi_points=old_udi))
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(new)],
    )
    assert result.exit_code == 1
    assert "does not cover today" in result.output


@pytest.mark.parametrize("series", ["udi", "cetes", "inflacion"])
def test_check_public_data_banxico_rejects_series_last_date_regression(
    tmp_path: Path, series: str
) -> None:
    today = _today()
    current_payload = _banxico_doc(today, leido_en=today - timedelta(days=1))
    new_payload = _banxico_doc(today)
    new_payload["series"][series]["datos"] = new_payload["series"][series]["datos"][:-1]
    current = _write_json(tmp_path / "current.json", current_payload)
    new = _write_json(tmp_path / "new.json", new_payload)
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(new), "--current", str(current)],
    )
    assert result.exit_code == 1
    assert "last date" in result.output


@pytest.mark.parametrize(
    ("series", "day_index", "value", "fragment"),
    [
        ("udi", 6, "9.000300", "UDI value changed"),
        ("cetes", 0, "6.36", "CETES value changed"),
        ("inflacion", 0, "38.00", "inflation value changed"),
    ],
)
def test_check_public_data_banxico_rejects_changed_overlap(
    tmp_path: Path,
    series: str,
    day_index: int,
    value: str,
    fragment: str,
) -> None:
    today = _today()
    current_payload = _banxico_doc(today, leido_en=today - timedelta(days=1))
    new_payload = copy.deepcopy(_banxico_doc(today))
    new_payload["series"][series]["datos"][day_index]["valor"] = value
    current = _write_json(tmp_path / "current.json", current_payload)
    new = _write_json(tmp_path / "new.json", new_payload)
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(new), "--current", str(current)],
    )
    assert result.exit_code == 1
    assert fragment in result.output
    accepted = runner.invoke(
        cli.app,
        [
            "check-public-data", "--kind", "banxico", "--new", str(new),
            "--current", str(current), "--accept-revisions",
        ],
    )
    assert accepted.exit_code == 0, accepted.output


def test_check_public_data_tasas_ignores_domains_of_the_published_file(tmp_path: Path) -> None:
    today = _today()
    published = _rates_doc(today)
    published["tasas"][0]["institucion"] = "Retirada"  # type: ignore[index]
    published["tasas"][0]["url"] = "https://retirada.test/x"  # type: ignore[index]
    current = _write_json(tmp_path / "current.json", published)
    new = _write_json(tmp_path / "new.json", _rates_doc(today))
    result = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "tasas", "--new", str(new), "--current", str(current)],
    )
    assert result.exit_code == 0, result.output


def test_check_public_data_banxico_udi_daily_change_must_stay_below_one_percent(
    tmp_path: Path,
) -> None:
    today = _today()
    bad_payload = _banxico_doc(today)
    udi = bad_payload["series"]["udi"]["datos"]
    previous = Decimal(udi[-2]["valor"])
    udi[-1]["valor"] = format(previous * Decimal("1.01"), "f")
    bad = _write_json(tmp_path / "bad.json", bad_payload)
    failed = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(bad)],
    )
    assert failed.exit_code == 1
    assert "1%" in failed.output

    good_payload = _banxico_doc(today)
    good_udi = good_payload["series"]["udi"]["datos"]
    previous_good = Decimal(good_udi[-2]["valor"])
    good_udi[-1]["valor"] = format(previous_good * Decimal("1.009"), "f")
    good = _write_json(tmp_path / "good.json", good_payload)
    passed = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(good)],
    )
    assert passed.exit_code == 0, passed.output


def test_check_public_data_rejects_unknown_kind_and_invalid_json(tmp_path: Path) -> None:
    invalid = tmp_path / "invalid.json"
    invalid.write_text('{"duplicate": 1, "duplicate": 2}', encoding="utf-8")
    duplicate = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "banxico", "--new", str(invalid)],
    )
    assert duplicate.exit_code == 1
    assert "duplicate" in duplicate.output

    today = _today()
    valid = _write_json(tmp_path / "valid.json", _rates_doc(today))
    unknown = runner.invoke(
        cli.app,
        ["check-public-data", "--kind", "otro", "--new", str(valid)],
    )
    assert unknown.exit_code == 1
    assert "tasas or banxico" in unknown.output


def _workflow(name: str) -> tuple[str, dict[str, object]]:
    text = (REPO_ROOT / ".github" / "workflows" / name).read_text(encoding="utf-8")
    return text, yaml.safe_load(text)


def test_public_workflow_triggers_permissions_concurrency_and_pins() -> None:
    savings_text, savings = _workflow("read-savings-rates.yml")
    banxico_text, banxico = _workflow("read-banxico.yml")
    assert savings.get("on", savings.get(True)) == {
        "workflow_dispatch": None,
        "schedule": [{"cron": "17 14 * * 1"}],
    }
    banxico_trigger = banxico.get("on", banxico.get(True))
    revisions = banxico_trigger["workflow_dispatch"]["inputs"].pop("accept_revisions")
    assert (revisions["type"], revisions["default"]) == ("boolean", False)
    assert banxico_trigger == {
        "workflow_dispatch": {"inputs": {}},
        "schedule": [{"cron": "41 13 * * *"}],
    }
    assert savings["permissions"] == {"contents": "read", "actions": "read"}
    assert banxico["permissions"] == {"contents": "read"}
    for workflow in (savings, banxico):
        assert workflow["concurrency"] == {
            "group": "public-data",
            "cancel-in-progress": False,
        }
        publish = workflow["jobs"]["publish"]
        assert publish["needs"] == "read"
        assert publish["permissions"] == {"contents": "write"}
        assert "secrets" not in repr(publish).lower()
        assert "github.ref == 'refs/heads/main'" in publish["if"]
        assert "github.event.repository.fork == false" in publish["if"]
        assert any(
            step.get("uses") == "actions/download-artifact@"
            "d3f86a106a0bac45b974a628896c90dbdf5c8093"
            for step in publish["steps"]
        )
    for text in (savings_text, banxico_text):
        assert "pull_request" not in text
        assert "pull_request_target" not in text
        assert "git push" not in text
        for match in re.finditer(r"uses:\s*([^\s#]+)", text):
            assert re.search(r"@[0-9a-f]{40}$", match.group(1)), match.group(1)
    assert "scripts/publish_public_data.sh tasas artifact/tasas.json" in savings_text
    assert "scripts/publish_public_data.sh banxico artifact/banxico.json" in banxico_text


def test_read_banxico_workflow_keeps_secret_out_of_publish_and_skips_cleanly() -> None:
    text, workflow = _workflow("read-banxico.yml")
    read_job = workflow["jobs"]["read"]
    publish_job = workflow["jobs"]["publish"]
    assert "secrets" not in repr(read_job.get("env", {})).lower()
    assert read_job["environment"] == "production"
    assert "github.ref == 'refs/heads/main'" in read_job["if"]
    assert "github.event.repository.fork == false" in read_job["if"]
    assert "environment" not in publish_job
    expressions = re.findall(r"\$\{\{.*?\}\}", text, flags=re.DOTALL)
    assert {item for item in expressions if "secrets" in item.lower()} == {
        "${{ secrets.BANXICO_API_KEY }}"
    }
    assert read_job["outputs"] == {"available": "${{ steps.key.outputs.available }}"}
    secret_steps = [
        step
        for step in read_job["steps"]
        if step.get("env", {}).get("BANXICO_API_KEY") == "${{ secrets.BANXICO_API_KEY }}"
    ]
    assert len(secret_steps) == 2
    assert text.count("${{ secrets.BANXICO_API_KEY }}") == 2
    check_step, read_step = secret_steps
    assert check_step["name"] == "Check BANXICO_API_KEY secret"
    assert check_step["id"] == "key"
    assert "::warning::" in check_step["run"]
    assert "BANXICO_API_KEY" in check_step["run"]
    assert "Settings > Environments > production > Environment secrets" in check_step["run"]
    assert "available=false" in check_step["run"]
    assert "available=true" in check_step["run"]
    assert "mbm read-banxico" in read_step["run"]
    assert "--save-response response.json" in read_step["run"]
    assert "--from 2021-01" in read_step["run"]
    assert "next_month" in read_step["run"]
    assert "+1 month" in read_step["run"]
    assert "--output banxico.csv" in read_step["run"]
    assert all(
        "secrets." not in step.get("run", "")
        for job in workflow["jobs"].values()
        for step in job["steps"]
    )
    assert not any(
        "echo" in line and "secrets." in line
        for job in workflow["jobs"].values()
        for step in job["steps"]
        for line in step.get("run", "").splitlines()
    )
    steps = read_job["steps"]
    assert steps[0] is check_step
    assert all(
        step.get("if") == "steps.key.outputs.available == 'true'"
        for step in steps
        if step is not check_step
    )
    export_steps = [
        step for step in steps if "mbm export-public-banxico" in step.get("run", "")
    ]
    assert len(export_steps) == 1
    assert "secrets" not in repr(export_steps[0]).lower()
    upload_steps = [
        step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@")
    ]
    assert len(upload_steps) == 1
    assert upload_steps[0]["with"]["name"] == "banxico"
    assert upload_steps[0]["with"]["path"] == "banxico.json"
    assert "response.json" not in upload_steps[0]["with"]["path"]
    assert "banxico.csv" not in upload_steps[0]["with"]["path"]
    assert "needs.read.outputs.available == 'true'" in publish_job["if"]
    assert "secrets" not in repr(publish_job).lower()


def test_publish_script_contract() -> None:
    script = (REPO_ROOT / "scripts" / "publish_public_data.sh").read_text(encoding="utf-8")
    assert "set -euo pipefail" in script
    assert 'branch="datos"' in script
    assert "--force" not in script
    assert "::add-mask::" in script
    assert "GIT_CONFIG_VALUE_0" in script
    assert "-c " not in script.split("GIT_CONFIG_COUNT")[0].split("GITHUB_TOKEN")[-1]
    assert "check-public-data" in script
    assert "github-actions[bot]" in script
    assert "git" in script and "push" in script
    assert "fetch" in script
    assert "rebase" in script
    assert "tasas.json" in script and "banxico.json" in script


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


def _run_publish(
    kind: str,
    new_file: Path,
    remote: Path,
) -> subprocess.CompletedProcess[str]:
    assert BASH is not None
    return subprocess.run(
        [
            BASH,
            (REPO_ROOT / "scripts" / "publish_public_data.sh").as_posix(),
            kind,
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


def _branch_files(remote: Path, branch: str = "datos") -> set[str]:
    output = _git("-C", str(remote), "ls-tree", "-r", "--name-only", branch).stdout
    return {line for line in output.splitlines() if line}


def _branch_content(remote: Path, path: str, branch: str = "datos") -> bytes:
    return subprocess.run(
        ["git", "-C", str(remote), "show", f"{branch}:{path}"],
        check=True,
        capture_output=True,
    ).stdout


@pytest.mark.skipif(BASH is None, reason="bash is not installed")
def test_publish_script_first_time_second_time_and_invalid_file(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "--quiet", str(remote))
    today = _today()

    first_payload = _banxico_doc(today, leido_en=today - timedelta(days=1))
    first = _write_json(tmp_path / "first.json", first_payload)
    first_run = _run_publish("banxico", first, remote)
    assert first_run.returncode == 0, first_run.stdout + first_run.stderr
    assert _branch_files(remote) == {"README.md", "banxico.json"}
    assert _branch_content(remote, "banxico.json") == first.read_bytes()
    author = _git("-C", str(remote), "log", "-1", "--format=%an <%ae>", "datos").stdout.strip()
    assert author == "github-actions[bot] <41898282+github-actions[bot]@users.noreply.github.com>"
    refs = _git("-C", str(remote), "for-each-ref", "--format=%(refname)", "refs/heads").stdout
    assert refs.splitlines() == ["refs/heads/datos"]
    readme_before = _branch_content(remote, "README.md")

    second_payload = _banxico_doc(today, leido_en=today)
    second = _write_json(tmp_path / "second.json", second_payload)
    second_run = _run_publish("banxico", second, remote)
    assert second_run.returncode == 0, second_run.stdout + second_run.stderr
    assert _branch_files(remote) == {"README.md", "banxico.json"}
    assert _branch_content(remote, "banxico.json") == second.read_bytes()
    assert _branch_content(remote, "README.md") == readme_before
    assert _git("-C", str(remote), "rev-list", "--count", "datos").stdout.strip() == "2"

    tip_before = _git("-C", str(remote), "rev-parse", "datos").stdout.strip()
    invalid_payload = copy.deepcopy(second_payload)
    invalid_payload["series"]["udi"]["datos"][3]["valor"] = "9.100000"
    invalid = _write_json(tmp_path / "invalid.json", invalid_payload)
    invalid_run = _run_publish("banxico", invalid, remote)
    assert invalid_run.returncode != 0
    assert "check failed" in invalid_run.stderr
    assert _git("-C", str(remote), "rev-parse", "datos").stdout.strip() == tip_before
    assert _branch_content(remote, "banxico.json") == second.read_bytes()

    tasas = _write_json(tmp_path / "tasas.json", _rates_doc(today))
    tasas_run = _run_publish("tasas", tasas, remote)
    assert tasas_run.returncode == 0, tasas_run.stdout + tasas_run.stderr
    assert _branch_files(remote) == {"README.md", "banxico.json", "tasas.json"}
    assert _branch_content(remote, "banxico.json") == second.read_bytes()
    assert _branch_content(remote, "tasas.json") == tasas.read_bytes()


@pytest.mark.skipif(BASH is None, reason="bash is not installed")
def test_publish_script_retries_once_after_rejected_push(tmp_path: Path) -> None:
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "--quiet", str(remote))
    today = _today()
    first = _write_json(
        tmp_path / "first.json",
        _banxico_doc(today, leido_en=today - timedelta(days=1)),
    )
    first_run = _run_publish("banxico", first, remote)
    assert first_run.returncode == 0, first_run.stdout + first_run.stderr

    marker = tmp_path / "reject-once"
    hook = remote / "hooks" / "pre-receive"
    hook.write_text(
        "#!/bin/sh\n"
        f'if [ ! -f "{marker.as_posix()}" ]; then\n'
        f'  touch "{marker.as_posix()}"\n'
        '  echo "rejected once for test" >&2\n'
        "  exit 1\n"
        "fi\n"
        "exit 0\n",
        encoding="utf-8",
        newline="\n",
    )
    hook.chmod(0o755)

    second_payload = _banxico_doc(today, leido_en=today)
    second = _write_json(tmp_path / "second.json", second_payload)
    second_run = _run_publish("banxico", second, remote)
    assert second_run.returncode == 0, second_run.stdout + second_run.stderr
    assert marker.is_file()
    assert "retrying once" in second_run.stderr
    assert _git("-C", str(remote), "rev-list", "--count", "datos").stdout.strip() == "2"
    assert _branch_content(remote, "banxico.json") == second.read_bytes()
